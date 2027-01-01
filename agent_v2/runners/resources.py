"""
Resource-management runners.

Action codes:
     2  send_resources
    10  send_resources (legacy alias)
    22  collect_resources   (recurring)
    23  modify_production
    24  dump_warehouse
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from math import ceil, floor
from typing import Any

from game_client.constants import GAME_AJAX_HEADERS
from core import switches
from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from sessions.game_session_service import LoginCooldownActive
from services import ship_wait
from services.island_donation import fetch_city_context
from services.production_views import ProductionViewError, LuxuryResearchRequired, production_template
from services.route_time import remember_route
from services.action_points import give_back_finished, wait_for_point
from services.resource_transport import (
    PortBlockedError,
    is_game_flag_set,
    split_shipment,
    account_ship_capacity,
    RESOURCE_ORDER,
    change_current_city,
    confirm_arrival,
    estimate_next_ship_availability,
    estimate_port_loading_per_minute,
    fetch_free_ships,
    prepare_transport,
    submit_transport,
)

logger = logging.getLogger(__name__)

COLLECT_INTERVAL = 15 * 60
MIN_DISTRIBUTE_RECHECK = 30 * 60
MAX_DISTRIBUTE_RECHECK = 12 * 3600
# N-93: a donor whose port would need longer than this to load what the cycle asks of it
# stays out of the plan (a city without a port loads about 600 an hour: 33h for 20,000)
DEFAULT_MAX_LOADING_MINUTES = 120
# N-94: "igualar" leaves alone a city that is within this share of the average. Accounts that
# were already level to a few percent kept shipping about a million units every 60 hours
# without getting any more level.
DEFAULT_EVENLY_TOLERANCE_PERCENT = 10
ACTION_POINTS_FEEDBACK = ("pontos de a", "action point", "aktionspunkt", "puntos de acci")
# N-437: a point comes back when a mission of the city ends: 15m, 30m, then 1h each (~10h before it is an error)
ACTION_POINTS_WAITS = (15 * 60, 30 * 60, 3600)
ACTION_POINTS_TRIES = 12
RESOURCE_KEYS = tuple(RESOURCE_ORDER)
RESOURCE_PRODUCED_MAP = {
    "wood": 0,
    "wine": 1,
    "marble": 2,
    "crystal": 3,
    "sulfur": 4,
}


def _to_int(raw: Any, default: int = 0, minimum: int | None = None) -> int:
    try:
        value = int(float(raw))
    except Exception:
        value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


def _to_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "y", "yes", "sim", "on"}


def _as_city_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    if isinstance(raw, dict):
        return [c for c in raw.values() if isinstance(c, dict)]
    return []


def _resource_amount(city: dict[str, Any], resource: str) -> int:
    return _to_int(city.get(resource, 0), 0, 0)


def _resource_capacity(city: dict[str, Any], resource: str) -> int:
    current = city.get("current_resources") if isinstance(city.get("current_resources"), dict) else {}
    max_resources = city.get("max_resources") if isinstance(city.get("max_resources"), dict) else {}
    key_map = {"wood": "resource", "wine": "1", "marble": "2", "crystal": "3", "sulfur": "4"}
    key = key_map[resource]
    cap = _to_int(max_resources.get(key, 0), 0, 0)
    if cap > 0:
        return cap
    current_amount = _to_int(current.get(key, 0), 0, 0)
    warehouse_capacity = _to_int(city.get("warehouse_capacity", 0), 0, 0)
    return max(current_amount, warehouse_capacity)


def _resource_production_per_hour(city: dict[str, Any], resource: str) -> int:
    if resource == "wood":
        return _to_int(city.get("resource_production_per_hour", 0), 0, 0)
    tradegood = _to_int(city.get("produced_tradegood", city.get("tradegood", 0)), 0, 0)
    if tradegood == RESOURCE_PRODUCED_MAP[resource]:
        return _to_int(city.get("tradegood_production_per_hour", 0), 0, 0)
    return 0


def _resource_net_per_hour(city: dict[str, Any], resource: str) -> int:
    production = _resource_production_per_hour(city, resource)
    if resource == "wine":
        return production - _to_int(city.get("wine_consumption", 0), 0, 0)
    return production


def _port_blocked(city: dict[str, Any]) -> bool:
    """The snapshot says this city's port is under blockade (N-75)."""
    return is_game_flag_set((city or {}).get("harbour_occupied"))


def _port_levels(city: dict[str, Any]) -> list[int] | None:
    """Levels of the city's trading ports; None when the snapshot has no buildings for it."""
    buildings = city.get("buildings")
    if not isinstance(buildings, list) or not buildings:
        return None
    return [
        _to_int(building.get("level"), 0, 0)
        for building in buildings
        if isinstance(building, dict) and str(building.get("building") or "").strip().lower() == "port"
    ]


def _loading_per_hour(city: dict[str, Any]) -> int | None:
    """What the city's ports load in an hour (estimate from their levels); None when unknown."""
    levels = _port_levels(city)
    return None if levels is None else estimate_port_loading_per_minute(levels) * 60


def _ships_needed(total: int, ship_capacity: int) -> int:
    return int(ceil(max(0, int(total)) / max(1, int(ship_capacity))))


def _scale_resources(resources: dict[str, int], limit: int) -> dict[str, int]:
    """The same mix of resources, cut down to at most ``limit`` in total."""
    clean = {name: max(0, int(amount or 0)) for name, amount in resources.items()}
    total = sum(clean.values())
    if limit <= 0 or total <= 0:
        return {}
    if total <= limit:
        return {name: amount for name, amount in clean.items() if amount > 0}
    scaled = {name: amount * limit // total for name, amount in clean.items()}
    return {name: amount for name, amount in scaled.items() if amount > 0}


def _is_action_points_feedback(feedbacks: list[dict[str, Any]]) -> bool:
    """The game refused the transport because the city has no action point left."""
    for entry in feedbacks or []:
        haystack = f"{entry.get('text') or ''} {entry.get('locakey') or ''}".lower().replace("_", " ")
        if any(token in haystack for token in ACTION_POINTS_FEEDBACK):
            return True
    return False


def _city_name(city: dict[str, Any]) -> str:
    return str(city.get("name") or city.get("city_name") or city.get("id") or "?")


def _normalize_reserved_map(raw: Any) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    if not isinstance(raw, dict):
        return out
    for city_id, bucket in raw.items():
        if not isinstance(bucket, dict):
            continue
        out[str(city_id).strip()] = {
            "wood": _to_int(bucket.get("wood"), 0, 0),
            "wine": _to_int(bucket.get("wine"), 0, 0),
            "marble": _to_int(bucket.get("marble"), 0, 0),
            "crystal": _to_int(bucket.get("crystal", bucket.get("glas")), 0, 0),
            "sulfur": _to_int(bucket.get("sulfur"), 0, 0),
        }
    return out


def _parse_snapshot_time(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:
        return None


def _positive_resource_signature(resources: dict[str, Any]) -> tuple[str, ...]:
    return tuple(name for name in RESOURCE_ORDER if _to_int(resources.get(name, 0), 0, 0) > 0)


def _format_cargo(resources: dict[str, int]) -> str:
    """"wood=1,772 wine=13,508": which resources go, for the hub to show under their icons (N-465)."""
    return " ".join(f"{name}={int(resources.get(name) or 0):,}" for name in RESOURCE_ORDER if int(resources.get(name) or 0) > 0)


def _format_resource_amounts(resources: dict[str, Any]) -> str:
    parts = [
        f"{name}={_to_int(resources.get(name), 0, 0):,}"
        for name in RESOURCE_ORDER
        if _to_int(resources.get(name), 0, 0) > 0
    ]
    return ", ".join(parts) if parts else "nenhum"


def _seconds_until(raw: Any) -> int | None:
    target = _parse_snapshot_time(raw)
    if target is None:
        return None
    now = datetime.now(timezone.utc)
    delta = int((target - now).total_seconds())
    return max(0, delta)


def _entry_delay_seconds(entry: dict[str, Any]) -> int | None:
    scheduled_delay = _seconds_until(entry.get("scheduled_for"))
    if scheduled_delay is not None and scheduled_delay > 0:
        return scheduled_delay
    eta_delay = _to_int(entry.get("eta_total_seconds"), 0, 0)
    if eta_delay > 0:
        return eta_delay
    return None


@register_runner(2)
@register_runner(10)
class SendResourcesRunner(BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        try:
            if str(inputs.get("monitor_mode") or "").strip().lower() == "arrival_check":
                return self._confirm_arrival(job, inputs)
            return self._dispatch_transport(job, inputs)
        except Exception as exc:
            if self.is_network_error(exc):
                return self.network_error_result(jid, exc)
            self.log(jid, "error", f"Send resources failed: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

    def _dispatch_transport(self, job: dict[str, Any], inputs: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        recovery = inputs.get("__recovery") if isinstance(inputs.get("__recovery"), dict) else {}
        previous_progress = recovery.get("previous_progress") if isinstance(recovery.get("previous_progress"), dict) else {}
        previous_phase = str(previous_progress.get("phase") or "").strip().lower()
        previous_meta = previous_progress.get("metadata") if isinstance(previous_progress.get("metadata"), dict) else {}

        from_city = str(inputs.get("from_city") or "").strip()
        to_city = str(inputs.get("to_city") or "").strip()
        if not from_city or not to_city:
            return RunnerResult(success=False, data={"error": "missing_city"})
        if from_city == to_city:
            return RunnerResult(success=False, data={"error": "same_city"})

        requested = {name: max(0, int(inputs.get(name, 0) or 0)) for name in RESOURCE_ORDER}
        if sum(requested.values()) <= 0:
            return RunnerResult(success=False, data={"error": "empty_resources"})

        use_freighters = bool(inputs.get("use_freighters"))
        transport_load_percent = int(inputs.get("transport_load_percent", 100) or 100)
        confirm_arrival_enabled = bool(inputs.get("confirm_arrival", True))
        confirmation_margin_minutes = max(0, int(inputs.get("confirmation_margin_minutes", 2) or 0))
        min_dispatch_total = max(0, int(inputs.get("min_dispatch_total", 0) or 0))

        if confirm_arrival_enabled and previous_phase == "dispatched":
            monitor_payload = previous_meta.get("monitor_payload") if isinstance(previous_meta.get("monitor_payload"), dict) else {}
            delay_seconds = _to_int(previous_meta.get("monitor_delay_seconds"), 0, 0)
            if monitor_payload and delay_seconds > 0:
                self.log(jid, "warn", "Recovery: transporte ja havia sido despachado; recriando apenas o monitor de chegada")
                self.hub.spawn_job(
                    jid,
                    action_code=2,
                    delay_seconds=delay_seconds,
                    inputs=monitor_payload,
                )
                return RunnerResult(success=True, data={"status": "recovered_monitor_only"})

        def merchant_hold(free):
            return self.ships_held(jid, ga_id, free=free)

        max_ships = max(0, int(inputs.get("max_ships", 0) or 0))
        distribution_route = bool(inputs.get("distribution_route"))
        # N-461: another shipment of this character has just seen the port without ships. A raid's loot has its own
        # ships kept (max_ships) and always looks.
        share_ships = switches.on(switches.SHARED_SHIPS) and bool(ga_id) and max_ships <= 0
        if share_ships:
            wait_seconds, seen_ago = ship_wait.wait_for(ga_id, use_freighters)
            if wait_seconds > 0:
                return self._wait_without_looking(job, inputs, use_freighters, wait_seconds, seen_ago, requested)
        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        try:
            plan = prepare_transport(
                client,
                from_city_id=from_city,
                to_city_id=to_city,
                requested=requested,
                use_freighters=use_freighters,
                capacity_percent=transport_load_percent,
                held_ships=merchant_hold,
                max_ships=max_ships,
            )
        except PortBlockedError as exc:
            # N-75: nothing was submitted, so no ship and no resource left the city
            self.log(jid, "warn", f"Envio nao realizado: {exc}. Nenhum barco ou recurso foi comprometido.")
            if ga_id:
                self.save_game_client(ga_id, client)
            try:
                # the snapshot did not know about the blockade: have it refreshed
                self.ensure_status_refresh(jid, game_account_id=ga_id)
            except LoginCooldownActive:
                raise
            except Exception as refresh_exc:
                self.log(jid, "warn", f"Nao foi possivel solicitar check_status: {refresh_exc}")
            blocked_cities = [{"city_id": state.city_id, "city_name": state.city_name, "port_controller": state.port_controller} for state in exc.blocked]
            if inputs.get("distribution_route"):
                # a route planned by the distribution: the next cycle plans again without these cities
                return RunnerResult(success=True, data={"status": "port_blocked", "blocked_cities": blocked_cities})
            return RunnerResult(success=False, data={"error": "port_blocked", "blocked_cities": blocked_cities})

        # N-317: a freighter is sent only when it arrives before the construction needs the cargo. The plan chose it
        # from an estimate; the game form shows the real time, and when it is late the cargo goes by merchant ship.
        needed_by_ts = _to_int(inputs.get("needed_by_ts"), 0, 0)
        if use_freighters and needed_by_ts > 0 and plan.total_dispatched > 0:
            late_by = int(time.time()) + int(plan.eta["total_seconds"]) - needed_by_ts
            if late_by > 0:
                self.log(
                    jid,
                    "info",
                    (
                        f"Cargueiro chegaria em {int(plan.eta['total_seconds']) // 60} min, {late_by // 60} min depois "
                        "de quando a obra precisa; vai por navio mercante"
                    ),
                )
                use_freighters = False
                inputs = {**inputs, "use_freighters": False}
                plan = prepare_transport(
                    client,
                    from_city_id=from_city,
                    to_city_id=to_city,
                    requested=requested,
                    use_freighters=False,
                    capacity_percent=transport_load_percent,
                    held_ships=merchant_hold,
                    max_ships=max_ships,
                )
        try:
            remember_route(
                from_city,
                to_city,
                travel_seconds=int(plan.eta["travel_seconds"]),
                freighters=use_freighters,
                loaded=int(plan.total_dispatched),
                loading_seconds=int(plan.eta["loading_seconds"]),
            )
        except Exception:
            logger.debug("remember_route failed", exc_info=True)

        ship_kind = "cargueiro" if use_freighters else "mercante"
        self.log(
            jid,
            "info",
            (
                f"Plano de transporte ({ship_kind}): {plan.origin.city_name} -> {plan.destination.city_name} | "
                f"solicitado={plan.total_requested:,} | despachavel={plan.total_dispatched:,} | "
                f"navios_livres={plan.free_transporters} | capacidade/navio={plan.effective_ship_capacity} "
                f"({plan.capacity_percent}% de {plan.ship_capacity}) | carga: {_format_cargo(requested)}"
            ),
        )
        self.log(
            jid,
            "info",
            (
                "ETA transporte: "
                f"fila={plan.eta['queue_seconds']}s | "
                f"carregamento={plan.eta['loading_seconds']}s | "
                f"viagem={plan.eta['travel_seconds']}s | "
                f"total={plan.eta['total_seconds']}s"
            ),
        )

        # N-93: a route planned by the distribution is not retried by itself. Whatever could
        # not go now (no ship, slow port, no action point, a leftover) goes back to the plan of
        # the next cycle, which sees the stock and the fleet as they are then. Before, each
        # route kept re-running every few minutes only to find there was still no ship.
        max_loading_seconds = _to_int(inputs.get("max_loading_seconds"), 0, 0)
        port_seconds = int(plan.eta["queue_seconds"]) + int(plan.eta["loading_seconds"])
        if distribution_route and max_loading_seconds > 0 and plan.total_dispatched > 0 and port_seconds > max_loading_seconds:
            self.log(
                jid,
                "warn",
                (
                    f"Envio não realizado: o porto de {plan.origin.city_name} levaria {port_seconds // 60} min "
                    f"(fila {int(plan.eta['queue_seconds']) // 60} min + carga {int(plan.eta['loading_seconds']) // 60} min) "
                    f"para despachar {plan.total_dispatched:,}; o limite é {max_loading_seconds // 60} min. "
                    "Nenhum barco ou recurso foi comprometido."
                ),
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(
                success=True,
                data={"status": "port_too_slow", "port_seconds": port_seconds, "limit_seconds": max_loading_seconds},
            )

        if min_dispatch_total > 0 and 0 < plan.total_dispatched < min_dispatch_total:
            self.log(
                jid,
                "warn",
                (
                    f"Despachavel abaixo do minimo util; envio cancelado. "
                    f"Solicitado={plan.total_requested:,} | despachavel={plan.total_dispatched:,} | "
                    f"minimo={min_dispatch_total:,}"
                ),
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(
                success=True,
                data={
                    "status": "dispatch_below_minimum",
                    "requested": plan.requested,
                    "remaining": plan.requested,
                    "minimum": min_dispatch_total,
                },
            )

        if share_ships and plan.free_transporters > 0:
            ship_wait.saw_ships(ga_id, use_freighters)
        if plan.free_transporters <= 0:
            reason = f"nenhum {ship_kind} livre agora"
        elif not any(plan.origin.available_resources.get(name, 0) for name in RESOURCE_ORDER if requested[name] > 0):
            reason = f"{plan.origin.city_name} não tem mais o recurso pedido"
        else:
            reason = f"{plan.destination.city_name} não tem espaço no armazém"
        if plan.total_dispatched <= 0 and distribution_route:
            self.log(
                jid,
                "warn",
                f"Envio não realizado: {reason}. A rota volta ao planejamento no próximo ciclo da distribuição.",
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(
                success=True,
                data={"status": "nothing_dispatchable", "free_ships": plan.free_transporters, "requested": plan.requested},
            )

        if plan.total_dispatched <= 0:
            wait_seconds = self._estimate_ship_wait_seconds(
                jid=jid,
                client=client,
                use_freighters=use_freighters,
                live=share_ships and plan.free_transporters <= 0,
            )
            if wait_seconds > 0:
                if share_ships and plan.free_transporters <= 0:
                    ship_wait.saw_none(ga_id, use_freighters, wait_seconds)
                    wait_seconds = ship_wait.capped(wait_seconds)
                self.log(jid, "warn", f"Sem capacidade imediata: {reason}; reagendando em {wait_seconds}s")
                self._retime_distribution_followup(jid=jid, job=job, delay_seconds=wait_seconds)
                if ga_id:
                    self.save_game_client(ga_id, client)
                return RunnerResult(
                    success=True,
                    reschedule_seconds=wait_seconds,
                    reschedule_inputs=inputs,
                    data={"status": "waiting_ships"},
                )
            return RunnerResult(success=False, data={"error": "nothing_dispatchable"})

        # N-434: a miracle only counts for ships that leave while it is on, so it comes before them
        from math import ceil

        from runners.miracle_speed import before_shipment, tell_hub

        ships_used = max(1, ceil(plan.total_dispatched / max(1, plan.effective_ship_capacity)))
        normal_seconds = int(plan.eta.get("normal_travel_seconds") or plan.eta["travel_seconds"])
        sea_note, reopened = before_shipment(
            self, client, job, lambda: self.get_snapshot(jid, ga_id), ships=ships_used, freighters=use_freighters,
            seconds=normal_seconds, free=plan.free_transporters)
        if reopened:
            # the temple's screen changed the city, the form's token and maybe the travel time
            plan = prepare_transport(
                client, from_city_id=from_city, to_city_id=to_city, requested=requested,
                use_freighters=use_freighters, capacity_percent=transport_load_percent, held_ships=merchant_hold,
                max_ships=max_ships)
            if plan.total_dispatched <= 0:
                self.log(jid, "warn", "Os barcos ou os recursos mudaram antes da saída. Nova tentativa em 1 min.")
                return RunnerResult(success=True, reschedule_seconds=60, reschedule_inputs=inputs,
                                    data={"status": "waiting_ships"})
            if sea_note.get("activated"):
                self.log(jid, "info", f"Viagem com Poseidon: {plan.eta['travel_seconds'] // 60} min em vez de {normal_seconds // 60} min")
        response = submit_transport(client, plan, use_freighters=use_freighters)
        if not response["ok"]:
            feedback_text = " | ".join(str(entry.get("text") or entry.get("locakey") or "") for entry in response["feedbacks"])
            no_points = _is_action_points_feedback(response["feedbacks"])
            planned = distribution_route or bool(inputs.get("construction_support"))   # its plan is made again
            tries = _to_int(inputs.get("_no_points_tries"), 0, 0)
            if no_points and not planned and tries < ACTION_POINTS_TRIES:
                wait_seconds = wait_for_point(self.hub, ga_id, from_city, ACTION_POINTS_WAITS[min(tries, len(ACTION_POINTS_WAITS) - 1)])
                self.log(
                    jid,
                    "warn",
                    (
                        f"{plan.origin.city_name} está sem pontos de ação; nada saiu. "
                        f"Nova tentativa em {wait_seconds // 60} min"
                    ),
                )
                if ga_id:
                    self.save_game_client(ga_id, client)
                return RunnerResult(
                    success=True,
                    reschedule_seconds=wait_seconds,
                    reschedule_inputs={**inputs, "_no_points_tries": tries + 1},
                    data={"status": "waiting_action_points", "from_city": from_city},
                )
            if planned and no_points:
                # the snapshot the plan was made from did not know: have it refreshed
                self.log(
                    jid,
                    "warn",
                    (
                        f"Envio não realizado: {plan.origin.city_name} está sem pontos de ação. "
                        "Nenhum barco ou recurso foi comprometido; a rota volta ao planejamento no próximo ciclo."
                    ),
                )
                if ga_id:
                    self.save_game_client(ga_id, client)
                try:
                    self.ensure_status_refresh(jid, game_account_id=ga_id)
                except LoginCooldownActive:
                    raise
                except Exception as refresh_exc:
                    self.log(jid, "warn", f"Nao foi possivel solicitar check_status: {refresh_exc}")
                return RunnerResult(success=True, data={"status": "no_action_points", "from_city": from_city})
            if distribution_route and not feedback_text:
                self.log(
                    jid,
                    "warn",
                    "O jogo não confirmou o envio; a rota volta ao planejamento no próximo ciclo da distribuição.",
                )
                if ga_id:
                    self.save_game_client(ga_id, client)
                return RunnerResult(success=True, data={"status": "submit_unconfirmed", "requested": plan.requested})
            if not feedback_text and plan.total_dispatched > 0 and plan.total_requested > plan.total_dispatched:
                wait_seconds = self._estimate_ship_wait_seconds(
                    jid=jid,
                    client=client,
                    use_freighters=use_freighters,
                )
                if wait_seconds <= 0:
                    wait_seconds = max(60, plan.eta["queue_seconds"] + 30)
                next_inputs = dict(inputs)
                next_inputs.update(plan.remaining)
                self.log(
                    jid,
                    "warn",
                    (
                        "Submit sem feedback conclusivo; assumindo envio parcial por falta de capacidade. "
                        f"Despachavel={plan.total_dispatched:,} | restante={sum(plan.remaining.values()):,} | "
                        f"nova tentativa em {wait_seconds}s"
                    ),
                )
                self._retime_distribution_followup(jid=jid, job=job, delay_seconds=wait_seconds)
                if ga_id:
                    self.save_game_client(ga_id, client)
                return RunnerResult(
                    success=True,
                    reschedule_seconds=wait_seconds,
                    reschedule_inputs=next_inputs,
                    data={
                        "status": "partial_dispatch_assumed",
                        "dispatched": plan.dispatched,
                        "remaining": plan.remaining,
                        "eta": plan.eta,
                    },
                )

            self.log(
                jid,
                "error",
                f"Falha ao enviar transporte: {feedback_text or 'sem feedback do jogo'}",
            )
            return RunnerResult(
                success=False,
                data={"error": "transport_submit_failed", "feedback": feedback_text},
            )

        self.log(
            jid,
            "info",
            (
                f"Transporte enviado ({ship_kind}): {plan.origin.city_name} -> {plan.destination.city_name} | "
                f"despachado={plan.total_dispatched:,} | carga: {_format_cargo(plan.dispatched)}"
            ),
        )

        if ga_id:
            tell_hub(self, jid, "ship", sea_note, origin_id=from_city, target_id=to_city, ships=ships_used,
                     freighters=use_freighters, seconds=int(plan.eta["travel_seconds"]),
                     normal_seconds=int(plan.eta.get("normal_travel_seconds") or 0),
                     loading_seconds=int(plan.eta["queue_seconds"]) + int(plan.eta["loading_seconds"]))

        # Desconta navios no snapshot (delta atômico no hub)
        if ga_id and plan.total_dispatched > 0:
            ship_cap = plan.ship_capacity or (50000 if use_freighters else 500)
            ships_used = max(1, ceil(plan.total_dispatched / max(1, ship_cap)))
            try:
                if use_freighters:
                    self.hub.patch_snapshot_ships(ga_id, delta_freighters=-ships_used)
                    self.log(jid, "info", f"  ↳ {ships_used} cargueiro(s) reservado(s) no snapshot")
                else:
                    self.hub.patch_snapshot_ships(ga_id, delta_transporters=-ships_used)
                    self.log(jid, "info", f"  ↳ {ships_used} mercante(s) reservado(s) no snapshot")
            except Exception as _exc:
                self.log(jid, "warn", f"  ↳ Falha ao patch snapshot ships: {_exc}")

        if ga_id:
            origin_after_dispatch = {
                name: max(0, int(plan.origin.available_resources.get(name, 0)) - int(plan.dispatched.get(name, 0)))
                for name in RESOURCE_ORDER
            }
            self._patch_city_resources(
                jid,
                ga_id,
                from_city,
                origin_after_dispatch,
                reason=f"saida de transporte para {plan.destination.city_name}",
            )
            self._patch_city_resources(
                jid,
                ga_id,
                to_city,
                {},
                incoming_delta=plan.dispatched,
                reason=f"transporte em rota de {plan.origin.city_name}",
            )

        monitor_payload = None
        monitor_delay = 0
        if confirm_arrival_enabled:
            monitor_delay = max(60, plan.eta["total_seconds"] + confirmation_margin_minutes * 60)
            monitor_payload = {
                "from_city": from_city,
                "from_city_name": plan.origin.city_name,
                "to_city": to_city,
                "to_city_name": plan.destination.city_name,
                "monitor_mode": "arrival_check",
                "baseline_destination": plan.destination.available_resources,
                "sent_resources": plan.dispatched,
                "sent_at_ts": int(time.time()),
                "probe_count": 0,
                "eta_queue_seconds": plan.eta["queue_seconds"],
                "eta_loading_seconds": plan.eta["loading_seconds"],
                "eta_travel_seconds": plan.eta["travel_seconds"],
                "eta_total_seconds": plan.eta["total_seconds"],
                "confirmation_margin_minutes": confirmation_margin_minutes,
                "use_freighters": use_freighters,
                "ship_capacity": int(plan.ship_capacity or 0),   # N-347: as the port showed it (Workshop cargo included)
            }
            internal_order_id = str(inputs.get("internal_order_id") or "").strip()
            if internal_order_id:
                monitor_payload["internal_order_id"] = internal_order_id
            self.checkpoint(
                jid,
                phase="dispatched",
                metadata={
                    "from_city": from_city,
                    "to_city": to_city,
                    "dispatched": plan.dispatched,
                    "monitor_delay_seconds": monitor_delay,
                    "monitor_payload": monitor_payload,
                },
            )
            self.hub.spawn_job(
                jid,
                action_code=2,
                delay_seconds=monitor_delay,
                inputs=monitor_payload,
            )
            self._retime_distribution_followup(jid=jid, job=job, delay_seconds=monitor_delay)
            self.log(
                jid,
                "info",
                (
                    "Monitor de chegada agendado: "
                    f"queue={plan.eta['queue_seconds']}s | "
                    f"loading={plan.eta['loading_seconds']}s | "
                    f"travel={plan.eta['travel_seconds']}s | "
                    f"check_em={monitor_delay}s"
                ),
            )

        remaining_total = sum(plan.remaining.values())
        if remaining_total > 0 and distribution_route:
            self.log(
                jid,
                "info",
                f"Restante de {remaining_total:,} não coube agora; fica para o próximo ciclo da distribuição.",
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(
                success=True,
                data={
                    "status": "partial_dispatch",
                    "dispatched": plan.dispatched,
                    "remaining": plan.remaining,
                    "eta": plan.eta,
                },
            )
        if remaining_total > 0:
            wait_seconds = 0
            if monitor_delay > 0:
                wait_seconds = monitor_delay
                ship_kind = "cargueiro" if use_freighters else "mercante"
                self.log(
                    jid,
                    "info",
                    (
                        f"[ShipAvail:{ship_kind}] usando ETA conhecido da propria remessa "
                        f"(monitor agendado) = {wait_seconds}s"
                    ),
                )
            else:
                wait_seconds = self._estimate_ship_wait_seconds(
                    jid=jid,
                    client=client,
                    use_freighters=use_freighters,
                )
            if wait_seconds <= 0:
                wait_seconds = max(60, plan.eta["queue_seconds"] + 30)
            next_inputs = dict(inputs)
            next_inputs.update(plan.remaining)
            self.log(jid, "warn", f"Restante pendente={remaining_total:,}; reagendando em {wait_seconds}s")
            self._retime_distribution_followup(jid=jid, job=job, delay_seconds=wait_seconds)
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(
                success=True,
                reschedule_seconds=wait_seconds,
                reschedule_inputs=next_inputs,
                data={
                    "status": "partial_dispatch",
                    "dispatched": plan.dispatched,
                    "remaining": plan.remaining,
                    "eta": plan.eta,
                },
            )

        if ga_id:
            self.save_game_client(ga_id, client)
        return RunnerResult(
            success=True,
            data={
                "status": "sent",
                "dispatched": plan.dispatched,
                "eta": plan.eta,
            },
        )

    def _estimate_known_chain_ship_delay(
        self,
        *,
        job_id: str,
        use_freighters: bool,
    ) -> tuple[int, dict[str, Any]] | tuple[None, None]:
        try:
            payload = self.hub.get_transport_support(job_id)
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel consultar ETAs da cadeia de transporte: {exc}")
            return None, None

        raw_entries = payload.get("entries") if isinstance(payload, dict) else []
        if not isinstance(raw_entries, list):
            return None, None

        candidates: list[tuple[int, dict[str, Any]]] = []
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("monitor_mode") or "").strip().lower() != "arrival_check":
                continue
            if bool(entry.get("use_freighters")) != bool(use_freighters):
                continue
            delay = _seconds_until(entry.get("scheduled_for"))
            if delay is None or delay <= 0:
                continue
            candidates.append((delay, entry))

        if not candidates:
            return None, None

        delay, chosen = min(candidates, key=lambda item: item[0])
        return max(60, int(delay)), chosen

    def _estimate_ship_wait_seconds(
        self,
        *,
        jid: str,
        client: Any,
        use_freighters: bool,
        live: bool = False,
    ) -> int:
        """``live`` (N-461): when the next ship is back comes from the game's movements list. The chain only knows its
        own shipments: one waited 18 h for a freighter-long trip while other ships came back in minutes."""
        if live:
            try:
                availability = estimate_next_ship_availability(client, use_freighters=use_freighters)
            except Exception as exc:  # noqa: BLE001 - the chain's estimate still serves
                self.log(jid, "warn", f"Lista de movimentos não lida: {exc}")
                availability = {}
            wait_seconds = int(availability.get("wait_seconds") or 0)
            if wait_seconds > 0:
                self._log_ship_availability_debug(jid, availability=availability, use_freighters=use_freighters)
                return wait_seconds
        known_delay, known_entry = self._estimate_known_chain_ship_delay(
            job_id=jid,
            use_freighters=use_freighters,
        )
        ship_kind = "cargueiro" if use_freighters else "mercante"
        if known_delay and known_entry:
            self.log(
                jid,
                "info",
                (
                    f"[ShipAvail:{ship_kind}] usando ETA conhecido da cadeia = {known_delay}s | "
                    f"origem={known_entry.get('from_city_name') or known_entry.get('from_city') or '?'} -> "
                    f"destino={known_entry.get('to_city_name') or known_entry.get('to_city') or '?'} | "
                    f"job={known_entry.get('job_id') or '?'}"
                ),
            )
            return known_delay

        availability = estimate_next_ship_availability(client, use_freighters=use_freighters)
        wait_seconds = int(availability.get("wait_seconds") or 0)
        if wait_seconds > 0:
            self._log_ship_availability_debug(jid, availability=availability, use_freighters=use_freighters)
        return wait_seconds

    def _wait_without_looking(self, job, inputs, use_freighters, wait_seconds, seen_ago, requested) -> RunnerResult:
        """N-461: the game said a moment ago, to another shipment, that no ship is free."""
        jid = job["job_id"]
        ship_kind = "cargueiro" if use_freighters else "mercante"
        if inputs.get("distribution_route"):
            self.log(jid, "warn", f"Envio não realizado: nenhum {ship_kind} livre agora (visto há {seen_ago}s). "
                                  "A rota volta ao planejamento no próximo ciclo da distribuição.")
            return RunnerResult(success=True, data={"status": "nothing_dispatchable", "free_ships": 0, "requested": requested})
        self.log(jid, "info", f"Nenhum {ship_kind} livre, visto no jogo há {seen_ago}s por outro envio desta conta; "
                              f"nova tentativa em {wait_seconds}s")
        self._retime_distribution_followup(jid=jid, job=job, delay_seconds=wait_seconds)
        return RunnerResult(success=True, reschedule_seconds=wait_seconds, reschedule_inputs=inputs,
                            data={"status": "waiting_ships"})

    def _log_ship_availability_debug(
        self,
        job_id: str,
        *,
        availability: dict[str, Any],
        use_freighters: bool,
    ) -> None:
        chosen = availability.get("chosen") if isinstance(availability.get("chosen"), dict) else {}
        entries = availability.get("entries") if isinstance(availability.get("entries"), list) else []
        fallback_used = bool(availability.get("fallback_used"))
        ship_kind = "cargueiro" if use_freighters else "mercante"
        if chosen:
            self.log(
                job_id,
                "info",
                (
                    f"[ShipAvail:{ship_kind}] wait={int(availability.get('wait_seconds') or 0)}s | "
                    f"fallback={'sim' if fallback_used else 'nao'} | "
                    f"escolhido mission={chosen.get('mission_text') or '?'} | "
                    f"returning={chosen.get('is_returning')} | "
                    f"origem={chosen.get('origin_city_name') or chosen.get('origin_city_id') or '?'} -> "
                    f"destino={chosen.get('target_city_name') or chosen.get('target_city_id') or '?'} | "
                    f"eta={int(chosen.get('eta_seconds') or 0)}s | "
                    f"fleet={chosen.get('fleet') or {}} | "
                    f"carga={int(chosen.get('resource_total') or 0):,}"
                ),
            )
        for idx, entry in enumerate(entries[:5], start=1):
            self.log(
                job_id,
                "info",
                (
                    f"[ShipAvail:{ship_kind}] cand#{idx} mission={entry.get('mission_text') or '?'} | "
                    f"returning={entry.get('is_returning')} | "
                    f"origem={entry.get('origin_city_name') or entry.get('origin_city_id') or '?'} -> "
                    f"destino={entry.get('target_city_name') or entry.get('target_city_id') or '?'} | "
                    f"eta={int(entry.get('eta_seconds') or 0)}s | "
                    f"fleet={entry.get('fleet') or {}} | "
                    f"carga={int(entry.get('resource_total') or 0):,}"
                ),
            )

    def _confirm_arrival(self, job: dict[str, Any], inputs: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        to_city = str(inputs.get("to_city") or "").strip()
        baseline = inputs.get("baseline_destination") or {}
        sent = inputs.get("sent_resources") or {}
        probe_count = max(0, int(inputs.get("probe_count", 0) or 0))
        from_city_name = str(inputs.get("from_city_name") or inputs.get("from_city") or "?")
        to_city_name = str(inputs.get("to_city_name") or to_city or "?")

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        result = confirm_arrival(client, to_city_id=to_city, baseline=baseline, sent=sent)

        if result.get("pending"):
            delay = max(60, int(result.get("next_check_seconds", 60)))
            self.log(
                jid,
                "info",
                f"Transporte {from_city_name} -> {to_city_name} ainda em rota; novo check em {delay}s",
            )
            self._retime_distribution_followup(jid=jid, job=job, delay_seconds=delay)
            if ga_id:
                self.save_game_client(ga_id, client)
            next_inputs = dict(inputs)
            next_inputs["probe_count"] = probe_count + 1
            return RunnerResult(
                success=True,
                reschedule_seconds=delay,
                reschedule_inputs=next_inputs,
                data={"status": "arrival_pending"},
            )

        if result.get("confirmed"):
            self.log(
                jid,
                "info",
                (
                    f"Chegada confirmada: {from_city_name} -> {to_city_name} | "
                    f"modo={result.get('confirmation_mode')} | "
                    f"entregue_detectado={int(result.get('delivered_amount', 0)):,}/"
                    f"{int(result.get('sent_total', 0)):,}"
                ),
            )
            if ga_id and isinstance(result.get("current"), dict):
                self._patch_city_resources(
                    jid,
                    ga_id,
                    to_city,
                    result["current"],
                    incoming_delta={name: -int(sent.get(name, 0) or 0) for name in RESOURCE_ORDER},
                    reason=f"chegada de transporte de {from_city_name}",
                )
            if sent:
                try:
                    self.hub.apply_construction_reservation_arrival(
                        job_id=str(job.get("root_job_id") or job.get("source_job_id") or jid),
                        city_id=to_city,
                        resources={name: int(sent.get(name, 0) or 0) for name in RESOURCE_ORDER if int(sent.get(name, 0) or 0) > 0},
                    )
                except Exception as exc:
                    self.log(jid, "warn", f"Nao foi possivel abater shortfall de construcao apos chegada: {exc}")
            # Libera navios no snapshot — chegada = barcos retornam (aprox)
            if ga_id:
                try:
                    used_freighters = bool(inputs.get("use_freighters"))
                    sent_total = sum(int(sent.get(n, 0) or 0) for n in RESOURCE_ORDER)
                    if sent_total > 0:
                        from math import ceil
                        cap = _to_int(inputs.get("ship_capacity"), 0, 0) or (50000 if used_freighters else 500)
                        ships = max(1, ceil(sent_total / cap))
                        if used_freighters:
                            self.hub.patch_snapshot_ships(ga_id, delta_freighters=ships)
                            self.log(jid, "info", f"  ↳ {ships} cargueiro(s) liberado(s) no snapshot")
                        else:
                            self.hub.patch_snapshot_ships(ga_id, delta_transporters=ships)
                            self.log(jid, "info", f"  ↳ {ships} mercante(s) liberado(s) no snapshot")
                except Exception as _exc:
                    self.log(jid, "warn", f"  ↳ Falha ao liberar ships no snapshot: {_exc}")
                self.save_game_client(ga_id, client)
            return RunnerResult(success=True, data={"status": "arrival_confirmed", **result})

        if probe_count < 2:
            self.log(
                jid,
                "warn",
                (
                    f"Chegada inconclusiva: {from_city_name} -> {to_city_name} | "
                    "movimento nao esta mais ativo e o delta de estoque ainda nao confirmou"
                ),
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            next_inputs = dict(inputs)
            next_inputs["probe_count"] = probe_count + 1
            self._retime_distribution_followup(jid=jid, job=job, delay_seconds=60)
            return RunnerResult(
                success=True,
                reschedule_seconds=60,
                reschedule_inputs=next_inputs,
                data={"status": "arrival_inconclusive", **result},
            )

        self.log(
            jid,
            "warn",
            (
                f"Chegada confirmada de forma fraca: {from_city_name} -> {to_city_name} | "
                "movimento nao esta mais ativo"
            ),
        )
        if ga_id and isinstance(result.get("current"), dict):
            self._patch_city_resources(
                jid,
                ga_id,
                to_city,
                result["current"],
                incoming_delta={name: -int(sent.get(name, 0) or 0) for name in RESOURCE_ORDER},
                reason=f"chegada fraca de transporte de {from_city_name}",
            )
        if sent:
            try:
                self.hub.apply_construction_reservation_arrival(
                    job_id=str(job.get("root_job_id") or job.get("source_job_id") or jid),
                    city_id=to_city,
                    resources={name: int(sent.get(name, 0) or 0) for name in RESOURCE_ORDER if int(sent.get(name, 0) or 0) > 0},
                )
            except Exception as exc:
                self.log(jid, "warn", f"Nao foi possivel abater shortfall de construcao apos chegada fraca: {exc}")
        if ga_id:
            self.save_game_client(ga_id, client)
        return RunnerResult(success=True, data={"status": "arrival_confirmed_weak", **result})

    def _retime_distribution_followup(
        self,
        *,
        jid: str,
        job: dict[str, Any],
        delay_seconds: int,
    ) -> None:
        root_job_id = str(job.get("root_job_id") or "").strip()
        if not root_job_id:
            return
        try:
            resp = self.hub.retime_root_followup_job(
                root_job_id=root_job_id,
                action_code=3,
                delay_seconds=max(0, int(delay_seconds)),
                exclude_job_id=str(job.get("job_id") or ""),
            )
            if resp.get("updated"):
                self.log(jid, "info", f"Proximo 3 reagendado pela cadeia raiz em {delay_seconds}s.")
        except Exception as exc:
            self.log(jid, "warn", f"Nao foi possivel reagendar o proximo 3 pelo ETA do transporte: {exc}")

    def _patch_city_resources(
        self,
        job_id: str,
        game_account_id: str,
        city_id: str,
        resources: dict[str, int],
        *,
        incoming_delta: dict[str, int] | None = None,
        reason: str,
    ) -> None:
        try:
            clean = {
                name: max(0, int(resources.get(name, 0) or 0))
                for name in RESOURCE_ORDER
                if name in resources
            }
            clean_delta = {
                name: int((incoming_delta or {}).get(name, 0) or 0)
                for name in RESOURCE_ORDER
            }
            self.hub.patch_snapshot_resources(
                game_account_id,
                city_id,
                resources=clean,
                incoming_delta=clean_delta,
            )
            self.log(job_id, "debug", f"Snapshot de recursos atualizado: cidade={city_id} | motivo={reason}")
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel atualizar snapshot de recursos: {exc}")


@register_runner(3)
@register_runner(1003)
class DistributeResourcesRunner(BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        selected_resources = [resource for resource in RESOURCE_KEYS if _to_bool(inputs.get(resource), False)]
        if not selected_resources:
            self.log(jid, "warn", "Nenhum recurso selecionado para distribuir")
            return RunnerResult(success=False, data={"error": "no_resources_selected"})

        selected_city_ids = [str(city_id) for city_id in (inputs.get("cities") or []) if str(city_id).strip()]
        if not selected_city_ids:
            self.log(jid, "warn", "Nenhuma cidade selecionada para distribuir")
            return RunnerResult(success=False, data={"error": "no_cities_selected"})
        # one city has nobody to trade with: without this the cycle asked for a status check and
        # came back every 5 min forever, since a fresh snapshot cannot add a second city
        if len(set(selected_city_ids)) < 2:
            self.log(jid, "warn", "Distribuicao precisa de pelo menos duas cidades marcadas; edite o job e marque as cidades")
            return RunnerResult(success=False, data={"error": "need_two_cities"})

        strategy = str(inputs.get("strategy") or "targets").strip().lower()
        minimum_stock = _to_int(inputs.get("minimum_stock", 20000), 20000, 0)
        target_stock = max(minimum_stock, _to_int(inputs.get("target_stock", 60000), 60000, 0))
        # strategy=evenly: ignore origin_reserve_stock — all surplus is available to send
        origin_reserve_stock = 0 if strategy == "evenly" else _to_int(inputs.get("origin_reserve_stock", 50000), 50000, 0)
        useful_transfer_min = _to_int(inputs.get("useful_transfer_min", 5000), 5000, 1)
        shipment_cap = _to_int(inputs.get("shipment_cap", 50000), 50000, 1)
        max_routes_per_cycle = _to_int(inputs.get("max_routes_per_cycle", 5), 5, 1)
        transport_load_percent = str(inputs.get("transport_load_percent", "100") or "100")
        confirm_arrival_enabled = _to_bool(inputs.get("confirm_arrival"), True)
        confirmation_margin_minutes = _to_int(inputs.get("confirmation_margin_minutes", 2), 2, 0)
        loop_enabled = _to_bool(inputs.get("loop_enabled"), True)
        # N-44: with staggering on (default), consecutive fleet dispatches in this
        # cycle get a widening random delay instead of firing back-to-back — a
        # metronome-even cadence dispatching several fleets inside one minute is a
        # recognizable bot pattern. Job input "dispatch_stagger": 0 turns it off.
        dispatch_stagger_enabled = _to_bool(inputs.get("dispatch_stagger"), True)
        max_loading_seconds = 60 * _to_int(
            inputs.get("max_loading_minutes", DEFAULT_MAX_LOADING_MINUTES), DEFAULT_MAX_LOADING_MINUTES, 0,
        )
        evenly_tolerance_percent = min(90, _to_int(
            inputs.get("evenly_tolerance_percent", DEFAULT_EVENLY_TOLERANCE_PERCENT), DEFAULT_EVENLY_TOLERANCE_PERCENT, 0,
        ))
        min_recheck_seconds = _to_int(inputs.get("min_recheck_minutes", 30), 30, 1) * 60
        max_recheck_seconds = _to_int(inputs.get("max_recheck_minutes", 720), 720, 5) * 60
        min_recheck_seconds = max(MIN_DISTRIBUTE_RECHECK, min_recheck_seconds)
        max_recheck_seconds = max(min_recheck_seconds, min(MAX_DISTRIBUTE_RECHECK, max_recheck_seconds))
        refresh_wait_seconds = min(300, min_recheck_seconds)

        snapshot = self._get_snapshot(jid, ga_id)
        if snapshot is None:
            self._ensure_status_refresh(jid, ga_id)
            return RunnerResult(success=True, reschedule_seconds=refresh_wait_seconds, data={"status": "waiting_snapshot"})

        if self.is_snapshot_stale(snapshot):
            self.log(jid, "warn", "Snapshot antigo demais para distribuir com seguranca; atualizando status")
            self._ensure_status_refresh(jid, ga_id)
            return RunnerResult(success=True, reschedule_seconds=refresh_wait_seconds, data={"status": "stale_snapshot"})

        snapshot_cities = _as_city_list(snapshot.get("cities"))
        city_map = {str(city.get("id")): city for city in snapshot_cities if str(city.get("id") or "").strip()}
        planned_cities = [city_map[city_id] for city_id in selected_city_ids if city_id in city_map]
        if len(planned_cities) < 2:
            missing = [city_id for city_id in selected_city_ids if city_id not in city_map]
            # N-287: one fresh reading may bring the city back; after it, the city is really not there and asking
            # again every 5 min only logs in for nothing. The long wait still notices the city if it returns.
            if not _to_bool(inputs.get("_cities_checked"), False):
                self.log(jid, "warn", f"Só {len(planned_cities)} das cidades marcadas apareceu na leitura; conferindo mais uma vez")
                self._ensure_status_refresh(jid, ga_id)
                return RunnerResult(success=True, reschedule_seconds=refresh_wait_seconds,
                                    reschedule_inputs={**inputs, "_cities_checked": True},
                                    data={"status": "insufficient_cities"})
            self.log(jid, "warn", f"{len(missing)} cidade(s) marcada(s) não existe(m) mais na conta; sem par para distribuir. "
                                  f"Próxima conferência em {max_recheck_seconds // 3600} h; edite o job para marcar outra cidade")
            return RunnerResult(success=True, reschedule_seconds=max_recheck_seconds, reschedule_inputs=inputs,
                                data={"status": "cities_gone", "missing": missing})
        inputs = {key: value for key, value in inputs.items() if key != "_cities_checked"}

        # N-75: a city whose port is blockaded can neither send nor receive by sea (the
        # same island included: goods always travel by ship), so it takes no part in the
        # plan: not as donor, not as destination, and not in the averages.
        blocked_cities = [city for city in planned_cities if _port_blocked(city)]
        if blocked_cities:
            planned_cities = [city for city in planned_cities if not _port_blocked(city)]
            blocked_text = ", ".join(
                _city_name(city) + (f" (por {city.get('port_controller_name')})" if city.get("port_controller_name") else "")
                for city in blocked_cities
            )
            self.log(
                jid, "warn",
                f"Porto bloqueado em {len(blocked_cities)} cidade(s): {blocked_text}. "
                f"Fora da distribuicao ate o bloqueio acabar; {len(planned_cities)} cidade(s) seguem no plano.",
            )
            if len(planned_cities) < 2:
                self.log(
                    jid, "warn",
                    "Distribuicao sem rotas neste ciclo: com os portos bloqueados restam menos de duas cidades "
                    "que podem enviar ou receber.",
                )
                # a fresh status is how the end of the blockade gets noticed
                self._ensure_status_refresh(jid, ga_id)
                return RunnerResult(
                    success=True,
                    reschedule_seconds=min_recheck_seconds if loop_enabled else 0,
                    reschedule_inputs=inputs if loop_enabled else None,
                    data={
                        "status": "ports_blocked",
                        "blocked_cities": [str(city.get("id")) for city in blocked_cities],
                        "eligible_cities": len(planned_cities),
                    },
                )

        reserved_by_city = self._get_construction_reservations(
            jid,
            ga_id,
            [str(city.get("id")) for city in planned_cities],
        )
        if reserved_by_city:
            touched = sum(1 for bucket in reserved_by_city.values() if any(int(v or 0) > 0 for v in bucket.values()))
            self.log(jid, "info", f"Reservas ativas de construcao detectadas em {touched} cidade(s); estoque reservado sera preservado")

        active_transport_entries = self._get_active_transport_entries(jid)
        # N-93: what each donor can take this cycle (port speed, action points)
        donor_cargo_limit, donor_missions, donor_logs = self._donor_limits(
            planned_cities,
            active_transport_entries,
            max_loading_seconds=max_loading_seconds,
            useful_transfer_min=useful_transfer_min,
            shipment_cap=shipment_cap,
        )
        for line in donor_logs:
            self.log(jid, "warn", line)

        allocations, planning = self._build_distribution_plan(
            planned_cities,
            selected_resources=selected_resources,
            strategy=strategy,
            minimum_stock=minimum_stock,
            target_stock=target_stock,
            origin_reserve_stock=origin_reserve_stock,
            useful_transfer_min=useful_transfer_min,
            shipment_cap=shipment_cap,
            reserved_by_city=reserved_by_city,
            donor_cargo_limit=donor_cargo_limit,
            evenly_tolerance_percent=evenly_tolerance_percent,
        )

        for line in planning["logs"]:
            self.log(jid, "info", line)

        route_entries = self._route_entries_from_allocations(
            allocations,
            planned_cities=planned_cities,
            useful_transfer_min=useful_transfer_min,
        )
        route_entries.sort(key=lambda item: (item["critical"], item.get("deviation", 0), item["total"]), reverse=True)
        base_snap = (snapshot.get("base_snapshot") or {}) if isinstance(snapshot, dict) else {}
        free_freighters = int(base_snap.get("free_freighters") or 0)
        merchant_cap, freighter_cap = account_ship_capacity(base_snap)   # N-347: with the Workshop's cargo levels

        # N-93: the routes of the cycle have to fit the merchant ships that are free. The
        # count comes from the game when there is something to send (one light request);
        # the snapshot's can be up to two hours old and counts as free the ships that are
        # still sailing back.
        load_percent = _to_int(transport_load_percent, 100, 0)
        merchant_capacity = max(1, merchant_cap * (load_percent if load_percent in (20, 40, 60, 80, 100) else 100) // 100)
        merchant_budget: int | None = None
        if base_snap.get("free_transporters") is not None:
            merchant_budget = _to_int(base_snap.get("free_transporters"), 0, 0)
        fleet_source = "snapshot"
        if route_entries:
            live_fleet = self._read_free_ships(job)
            if live_fleet is not None:
                self._sync_snapshot_ships(jid, ga_id, base_snap, live_fleet)
                merchant_budget = live_fleet["transporters"]
                free_freighters = live_fleet["freighters"]
                fleet_source = "jogo"
        if merchant_budget is not None and route_entries:
            # sends of this chain that are lined up but have not left yet already count on ships
            committed = sum(
                _ships_needed(sum(entry["resources"].values()), merchant_capacity)
                for entry in active_transport_entries
                if not entry.get("monitor_mode") and not entry.get("use_freighters")
            )
            self.log(
                jid,
                "info",
                (
                    f"Frota ({fleet_source}): {merchant_budget} mercante(s) livre(s)"
                    + (f", {committed} já contado(s) para envios pendentes" if committed else "")
                    + f" | capacidade/navio={merchant_capacity}"
                ),
            )
            merchant_budget = max(0, merchant_budget - committed)
        fleet_short = 0
        below_minimum = 0

        total_routes = len(route_entries)
        if total_routes > max_routes_per_cycle:
            self.log(
                jid,
                "warn",
                f"Plano gerou {total_routes} rotas; selecionando até {max_routes_per_cycle} viáveis neste ciclo",
            )

        # Recursos JA EM TRANSITO por destino (todas as rotas ativas da cadeia).
        # Precisam ser descontados do espaco livre, senao o runner acha que cabe
        # e manda de novo -> estoura o armazem na chegada (N-55).
        incoming_by_dest: dict[str, dict[str, int]] = {}
        for _e in active_transport_entries:
            _tc = str(_e.get("to_city") or "")
            if not _tc:
                continue
            _bucket = incoming_by_dest.setdefault(_tc, {})
            for _name, _amt in (_e.get("resources") or {}).items():
                _bucket[_name] = _bucket.get(_name, 0) + max(0, _to_int(_amt, 0))

        actions_spawned = 0
        skipped_full = 0
        # N-44: cumulative stagger applied to each fleet dispatch below — the first
        # one goes out immediately, each subsequent one waits a bit longer than the
        # last (widening window), so the batch as a whole loses its metronome cadence.
        dispatch_delay = 0.0
        dispatches_made = 0
        for route in route_entries:
            if actions_spawned >= max_routes_per_cycle:
                break

            dest_city = city_map.get(str(route["to_city"]))
            dest_incoming = incoming_by_dest.get(str(route["to_city"]), {})

            blocked_resources: list[str] = []
            viable_resources: dict[str, int] = {}
            for res, amount in route["resources"].items():
                if amount <= 0:
                    continue
                # capacidade do armazem para o recurso (com fallback robusto)
                cap_res = _resource_capacity(dest_city, res) if dest_city else 0
                if cap_res > 0:
                    current = _to_int((dest_city or {}).get(res), 0)
                    incoming = _to_int(dest_incoming.get(res), 0)
                    free = max(0, cap_res - current - incoming)
                    if free < useful_transfer_min:
                        blocked_resources.append(f"{res} (livre={free:,})")
                        continue
                    viable_resources[res] = min(amount, free)
                else:
                    # capacidade desconhecida: nao arrisca estourar, so o minimo util
                    viable_resources[res] = min(amount, useful_transfer_min)

            if blocked_resources:
                self.log(
                    jid, "info",
                    f"Armazém cheio em {route['to_city_name']}: {', '.join(blocked_resources)} — tentando próxima rota",
                )
                skipped_full += 1

            if not viable_resources:
                continue

            donor_id = str(route["from_city"])
            # a critical route (destination below its minimum stock) may go smaller, never below a ship load
            route_min = min(useful_transfer_min, merchant_cap) if route["critical"] else useful_transfer_min
            if sum(viable_resources.values()) < route_min:
                below_minimum += 1
                self.log(
                    jid, "info",
                    (
                        f"Rota {route['from_city_name']} -> {route['to_city_name']} ficaria com "
                        f"{sum(viable_resources.values()):,}, abaixo do mínimo útil de {route_min:,}; não enviada"
                    ),
                )
                continue
            if donor_missions.get(donor_id, 1) <= 0:
                self.log(
                    jid, "info",
                    f"Rota {route['from_city_name']} -> {route['to_city_name']} adiada: {route['from_city_name']} sem ponto de ação livre",
                )
                continue

            # Cargueiros globais: split em N spawns (cargueiros + sobra mercantes)
            freighter_threshold = _to_int(inputs.get("freighter_threshold", 30000), 30000, 0)

            splits = split_shipment(
                viable_resources,
                threshold=freighter_threshold,
                free_freighters=free_freighters,
                freighter_capacity=freighter_cap,
            )
            if not splits:
                splits = [(viable_resources, False)]

            route_spawned = False
            route_spawned_resources = {name: 0 for name in RESOURCE_ORDER}
            for chunk, use_freighters in splits:
                remaining_chunk, covered_chunk = self._subtract_active_transport_support(
                    active_transport_entries,
                    from_city=str(route["from_city"]),
                    to_city=str(route["to_city"]),
                    use_freighters=use_freighters,
                    resources=chunk,
                )
                if not remaining_chunk:
                    self.log(
                        jid,
                        "info",
                        (
                            f"Rota ja coberta por transporte ativo: "
                            f"{route['from_city_name']} -> {route['to_city_name']} | "
                            f"modal={'cargueiro' if use_freighters else 'mercante'} | "
                            f"planejado={_format_resource_amounts(chunk)} | "
                            f"ativo={_format_resource_amounts(covered_chunk)}"
                        ),
                    )
                    continue
                if covered_chunk:
                    self.log(
                        jid,
                        "info",
                        (
                            f"Rota parcialmente coberta por transporte ativo: "
                            f"{route['from_city_name']} -> {route['to_city_name']} | "
                            f"modal={'cargueiro' if use_freighters else 'mercante'} | "
                            f"planejado={_format_resource_amounts(chunk)} | "
                            f"ativo={_format_resource_amounts(covered_chunk)} | "
                            f"restante={_format_resource_amounts(remaining_chunk)}"
                        ),
                    )
                if donor_missions.get(donor_id, 1) <= 0:
                    break
                chunk_total = sum(remaining_chunk.values())
                if chunk_total < route_min:
                    # what is left after the transport already on its way is not worth a trip
                    below_minimum += 1
                    self.log(
                        jid, "info",
                        (
                            f"Resto de {chunk_total:,} em {route['from_city_name']} -> {route['to_city_name']} "
                            f"abaixo do mínimo útil de {route_min:,}; não enviado"
                        ),
                    )
                    continue
                if not use_freighters and merchant_budget is not None:
                    ships = _ships_needed(chunk_total, merchant_capacity)
                    if ships > merchant_budget:
                        fitted = _scale_resources(remaining_chunk, merchant_budget * merchant_capacity)
                        if sum(fitted.values()) < route_min:
                            fleet_short += 1
                            self.log(
                                jid, "warn",
                                (
                                    f"Frota insuficiente para {route['from_city_name']} -> {route['to_city_name']}: "
                                    f"{chunk_total:,} pede {ships} mercante(s) e há {merchant_budget} livre(s); "
                                    "a rota espera a volta dos navios"
                                ),
                            )
                            continue
                        self.log(
                            jid, "info",
                            (
                                f"Rota {route['from_city_name']} -> {route['to_city_name']} reduzida de {chunk_total:,} "
                                f"para {sum(fitted.values()):,}: é o que {merchant_budget} mercante(s) livre(s) levam"
                            ),
                        )
                        remaining_chunk = fitted
                    merchant_budget -= _ships_needed(sum(remaining_chunk.values()), merchant_capacity)
                child_inputs = {
                    # tells the dispatch that a blockade found at the last minute is
                    # something the next cycle deals with, not a failure (N-75)
                    "distribution_route": True,
                    "from_city": route["from_city"],
                    "from_city_name": route["from_city_name"],
                    "to_city": route["to_city"],
                    "to_city_name": route["to_city_name"],
                    "transport_load_percent": transport_load_percent,
                    "use_freighters": use_freighters,
                    "confirm_arrival": confirm_arrival_enabled,
                    "confirmation_margin_minutes": confirmation_margin_minutes,
                    # N-93: what the fleet cannot take now is not sent in crumbs
                    "min_dispatch_total": min(route_min, sum(remaining_chunk.values())),
                    "max_loading_seconds": max_loading_seconds,
                    **remaining_chunk,
                }
                dispatch_delay = self._next_dispatch_delay(
                    dispatch_delay, dispatches_made, dispatch_stagger_enabled,
                )
                self.hub.spawn_job(
                    jid, action_code=2, inputs=child_inputs,
                    delay_seconds=int(round(dispatch_delay)) if dispatch_stagger_enabled else 0,
                )
                dispatches_made += 1
                route_spawned = True
                if donor_id in donor_missions:
                    donor_missions[donor_id] -= 1
                for key, value in remaining_chunk.items():
                    route_spawned_resources[key] = route_spawned_resources.get(key, 0) + int(value)
                active_transport_entries.append(
                    {
                        "from_city": str(route["from_city"]),
                        "to_city": str(route["to_city"]),
                        "use_freighters": bool(use_freighters),
                        "resources": {key: int(value) for key, value in remaining_chunk.items() if int(value) > 0},
                        "scheduled_for": "",
                    }
                )
                chunk_total = sum(remaining_chunk.values())
                if use_freighters:
                    n = max(1, chunk_total // 50000 + (1 if chunk_total % 50000 else 0))
                    free_freighters = max(0, free_freighters - n)
                    self.log(jid, "info",
                        f"  ↳ cargueiro × {n} ({chunk_total:,}) — cargueiros restantes: {free_freighters}")
                else:
                    n = max(1, chunk_total // 500 + (1 if chunk_total % 500 else 0))
                    self.log(jid, "info",
                        f"  ↳ mercante × {n} ({chunk_total:,})")
            if route_spawned:
                actions_spawned += 1
                self.log(
                    jid,
                    "info",
                    (
                        f"Job de remessa criado: {route['from_city_name']} -> {route['to_city_name']} | "
                        f"total={sum(route_spawned_resources.values()):,} | "
                        + ", ".join(f"{key}={value:,}" for key, value in route_spawned_resources.items() if value > 0)
                    ),
                )

        next_seconds = 0
        if loop_enabled:
            next_seconds = self._choose_next_distribution_check(
                planned_cities,
                selected_resources=selected_resources,
                minimum_stock=minimum_stock,
                actions_spawned=actions_spawned,
                min_recheck_seconds=min_recheck_seconds,
                max_recheck_seconds=max_recheck_seconds,
            )
            concrete_delay = self._choose_next_transport_followup_delay(active_transport_entries)
            if concrete_delay is not None:
                next_seconds = max(min_recheck_seconds, concrete_delay)
            elif total_routes > max_routes_per_cycle or fleet_short:
                # routes left over (too many for one cycle, or no ship for them): look again soon
                next_seconds = min(next_seconds, min_recheck_seconds)
            self.log(jid, "info", f"Proxima avaliacao de distribuicao em {next_seconds}s")

        if fleet_short:
            self.log(
                jid, "info",
                f"{fleet_short} rota(s) ficaram para depois por falta de navio livre; serão planejadas de novo no próximo ciclo",
            )
        data = {
            "status": "ok",
            "actions_spawned": actions_spawned,
            "planned_routes": total_routes,
            "selected_resources": selected_resources,
            "fleet_short_routes": fleet_short,
            "below_minimum_routes": below_minimum,
        }
        return RunnerResult(
            success=True,
            reschedule_seconds=next_seconds if loop_enabled else 0,
            reschedule_inputs=inputs if loop_enabled else None,
            data=data,
        )

    def _build_distribution_plan(
        self,
        cities: list[dict[str, Any]],
        *,
        selected_resources: list[str],
        strategy: str,
        minimum_stock: int,
        target_stock: int,
        origin_reserve_stock: int,
        useful_transfer_min: int,
        shipment_cap: int,
        reserved_by_city: dict[str, dict[str, int]] | None = None,
        donor_cargo_limit: dict[str, int] | None = None,
        evenly_tolerance_percent: int = 0,
    ) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
        allocations: dict[tuple[str, str], dict[str, Any]] = {}
        logs: list[str] = []
        reserved_by_city = reserved_by_city or {}
        # N-93: how much each limited donor may still give in this cycle, over all resources
        # (cities that are not here have no limit; 0 means "not a donor now")
        donor_budget = {str(city_id): max(0, int(limit)) for city_id, limit in (donor_cargo_limit or {}).items()}

        def can_donate(city_id: str) -> bool:
            return city_id not in donor_budget or donor_budget[city_id] >= useful_transfer_min

        for resource in selected_resources:
            deficits: dict[str, dict[str, Any]] = {}
            donors: dict[str, dict[str, Any]] = {}
            total_amount = 0
            total_need = 0
            total_available = 0

            # Pre-compute totals for evenly
            if strategy == "evenly":
                # N-95 (decided by Rodrigo, 12/10/2026): level the REAL stock. What a city reserved
                # for its own buildings is only the floor of what it gives: it never leaves.
                # Before, the reservation took the resource out of the distribution altogether
                # (it saw 0 of 3.77 million of wood in an account with a plan in every city) and
                # the cities stayed 2 to 5 times apart.
                total_amount = sum(_resource_amount(c, resource) for c in cities)
                avg_stock = floor(total_amount / max(1, len(cities)))
                reserved_total = 0
                # N-94: a city inside the band is left alone. A route needs one end outside it:
                # a pile is spread to the cities below the average, a hole is filled from the
                # ones above, and cities that are all about level trade nothing.
                band = 0
                if evenly_tolerance_percent > 0:
                    band = max(useful_transfer_min, floor(avg_stock * evenly_tolerance_percent / 100))
                outside_count = 0
                for city in cities:
                    city_id = str(city.get("id"))
                    reserved_amount = _to_int((reserved_by_city.get(city_id) or {}).get(resource), 0, 0)
                    amount = _resource_amount(city, resource)
                    reserved_total += min(amount, reserved_amount)
                    is_producer = _resource_production_per_hour(city, resource) > 0
                    need = max(0, avg_stock - amount)
                    # it gives down to the average, or down to what it reserved, whichever is higher
                    available = max(0, amount - max(avg_stock, reserved_amount))
                    surplus = max(0, amount - avg_stock)
                    outside = max(need, surplus) >= band
                    outside_count += int(outside and band > 0)
                    if need > 0:
                        deficits[city_id] = {
                            "city": city,
                            "need": need,
                            "critical_gap": 0,
                            "is_producer": is_producer,
                            "outside": outside,
                            "deviation": need,
                        }
                        total_need += need
                    if available >= useful_transfer_min and can_donate(city_id):
                        donors[city_id] = {
                            "city": city,
                            "available": available,
                            "is_producer": is_producer,
                            "outside": outside,
                            "deviation": surplus,
                        }
                        total_available += available
                if reserved_total:
                    logs.append(
                        f"Reservado para obras em {resource}: {reserved_total:,} de {total_amount:,}; "
                        "fica na cidade que reservou, o resto e nivelado"
                    )
                if band > 0:
                    logs.append(
                        f"Tolerancia {resource}: {evenly_tolerance_percent}% da media ({avg_stock:,}) = {band:,} | "
                        f"{outside_count} cidade(s) fora da faixa"
                        + ("" if outside_count else "; nada a igualar")
                    )
            else:
                for city in cities:
                    city_id = str(city.get("id"))
                    reserved_amount = _to_int((reserved_by_city.get(city_id) or {}).get(resource), 0, 0)
                    amount = max(0, _resource_amount(city, resource) - reserved_amount)
                    total_amount += amount
                    capacity = _resource_capacity(city, resource)
                    effective_target = min(target_stock, capacity) if capacity > 0 else target_stock
                    effective_minimum = min(minimum_stock, effective_target)
                    need = max(0, effective_target - amount)
                    critical_gap = max(0, effective_minimum - amount)
                    reserve = min(origin_reserve_stock, amount)
                    available = max(0, amount - reserve)
                    if need > 0:
                        deficits[city_id] = {
                            "city": city,
                            "need": need,
                            "critical_gap": critical_gap,
                            "is_producer": _resource_production_per_hour(city, resource) > 0,
                        }
                        total_need += need
                    if available >= useful_transfer_min and can_donate(city_id):
                        donors[city_id] = {
                            "city": city,
                            "available": available,
                            "is_producer": _resource_production_per_hour(city, resource) > 0,
                        }
                        total_available += available

            logs.append(
                (
                    f"Planejamento {resource}: cidades={len(cities)} | estoque_total={total_amount:,} | "
                    f"necessidade_total={total_need:,} | disponivel_total={total_available:,}"
                )
            )

            if not deficits or not donors:
                continue

            recipient_order = sorted(
                deficits.values(),
                key=lambda item: (
                    item["critical_gap"] > 0,
                    not item["is_producer"] if strategy == "producer_to_non_producer" else False,
                    item["need"],
                ),
                reverse=True,
            )
            donor_order = sorted(
                donors.values(),
                key=lambda item: (
                    item["is_producer"] if strategy == "producer_to_non_producer" else False,
                    item["available"],
                ),
                reverse=True,
            )

            for recipient in recipient_order:
                remaining = int(recipient["need"])
                if remaining <= 0:
                    continue

                for donor in donor_order:
                    if donor["city"]["id"] == recipient["city"]["id"]:
                        continue
                    available = int(donor["available"])
                    if available < useful_transfer_min and remaining >= useful_transfer_min:
                        continue
                    if available <= 0:
                        continue

                    if not (donor.get("outside", True) or recipient.get("outside", True)):
                        continue                    # both within the tolerance: not worth a trip

                    route_key = (str(donor["city"]["id"]), str(recipient["city"]["id"]), resource)
                    route_entry = allocations.setdefault(
                        route_key,
                        {
                            "from_city": str(donor["city"]["id"]),
                            "to_city": str(recipient["city"]["id"]),
                            "from_city_name": _city_name(donor["city"]),
                            "to_city_name": _city_name(recipient["city"]),
                            "resources": defaultdict(int),
                            "total": 0,
                            "critical": False,
                            "deviation": 0,
                        },
                    )
                    route_remaining = shipment_cap - int(route_entry["total"])
                    if route_remaining <= 0:
                        continue

                    send_amount = min(remaining, available, route_remaining)
                    donor_id = str(donor["city"]["id"])
                    if donor_id in donor_budget:
                        send_amount = min(send_amount, donor_budget[donor_id])
                    if send_amount <= 0:
                        continue

                    route_entry["resources"][resource] += int(send_amount)
                    route_entry["total"] += int(send_amount)
                    route_entry["critical"] = bool(route_entry["critical"] or recipient["critical_gap"] > 0)
                    # how far from level the worst end of the route was: what orders the cycle
                    route_entry["deviation"] = max(
                        int(route_entry["deviation"]),
                        int(donor.get("deviation", donor["available"])),
                        int(recipient.get("deviation", recipient["need"])),
                    )
                    donor["available"] -= int(send_amount)
                    if donor_id in donor_budget:
                        donor_budget[donor_id] -= int(send_amount)
                    remaining -= int(send_amount)

                    if remaining <= 0:
                        break

        return allocations, {"logs": logs}

    def _donor_limits(
        self,
        cities: list[dict[str, Any]],
        active_entries: list[dict[str, Any]],
        *,
        max_loading_seconds: int,
        useful_transfer_min: int,
        shipment_cap: int,
    ) -> tuple[dict[str, int], dict[str, int], list[str]]:
        """What each city can give in this cycle: ({city: cargo limit}, {city: missions left}, logs).

        A city missing from the first map has no cargo limit; one with 0 is not a donor now.
        A city missing from the second has an unknown number of action points (no limit).
        """
        cargo_limit: dict[str, int] = {}
        missions: dict[str, int] = {}
        logs: list[str] = []
        pending_cargo: dict[str, int] = defaultdict(int)
        active_missions: dict[str, int] = defaultdict(int)
        for entry in active_entries:
            origin = str(entry.get("from_city") or "")
            if not origin:
                continue
            active_missions[origin] += 1
            if not entry.get("monitor_mode"):          # lined up, not loaded yet
                pending_cargo[origin] += sum(max(0, _to_int(value, 0)) for value in (entry.get("resources") or {}).values())

        for city in cities:
            city_id = str(city.get("id"))
            name = _city_name(city)
            if city.get("action_points_current") is not None:
                left = _to_int(city.get("action_points_current"), 0, 0)
                maximum = _to_int(city.get("action_points_max"), 0, 0)
                if maximum > 0:
                    # the snapshot can be older than the transports that are out right now
                    left = min(left, max(0, maximum - active_missions[city_id]))
                missions[city_id] = left
                if left <= 0:
                    cargo_limit[city_id] = 0
                    logs.append(f"{name} fica de fora como doadora neste ciclo: sem ponto de ação livre")
                    continue
            per_hour = _loading_per_hour(city)
            if max_loading_seconds <= 0 or per_hour is None:
                continue
            budget = int(per_hour * max_loading_seconds / 3600) - pending_cargo[city_id]
            if budget >= useful_transfer_min:
                cargo_limit[city_id] = budget
                continue
            cargo_limit[city_id] = 0
            levels = [level for level in (_port_levels(city) or []) if level > 0]
            port_text = "sem porto" if not levels else "porto nível " + "+".join(str(level) for level in levels)
            if pending_cargo[city_id] and int(per_hour * max_loading_seconds / 3600) >= useful_transfer_min:
                logs.append(
                    f"{name} fica de fora como doadora neste ciclo: já tem {pending_cargo[city_id]:,} na fila do porto "
                    f"({port_text}, ~{per_hour:,}/h; limite de {max_loading_seconds // 60} min de carga)"
                )
            else:
                logs.append(
                    f"{name} fica de fora como doadora: {port_text}, carrega ~{per_hour:,}/h "
                    f"(uma rota de {shipment_cap:,} levaria {shipment_cap / max(1, per_hour):.1f}h; "
                    f"limite de {max_loading_seconds // 60} min)"
                )
        return cargo_limit, missions, logs

    def _read_free_ships(self, job: dict[str, Any]) -> dict[str, int] | None:
        """Trade ships free right now, from the game; None when it cannot be read (the snapshot's count is used)."""
        jid = job["job_id"]
        ga_id = job.get("game_account_id")
        try:
            creds = self.resolve_credentials(job["account_id"], {}, game_account_id=ga_id)
            if not creds:
                return None
            client = self.get_or_login_game_client(jid, job["account_id"], ga_id, creds)
            fleet = fetch_free_ships(client)
            if ga_id:
                self.save_game_client(ga_id, client)
        except LoginCooldownActive:
            raise
        except Exception as exc:
            self.log(jid, "warn", f"Não foi possível ler os navios livres no jogo ({exc}); usando a contagem do snapshot")
            return None
        if not isinstance(fleet, dict):
            return None
        try:
            return {"transporters": max(0, int(fleet["transporters"])), "freighters": max(0, int(fleet["freighters"]))}
        except (KeyError, TypeError, ValueError):
            return None

    def _sync_snapshot_ships(
        self,
        job_id: str,
        game_account_id: str,
        base_snapshot: dict[str, Any],
        fleet: dict[str, int],
    ) -> None:
        """Bring the snapshot's free-ship counters to what the game has just said."""
        delta_transporters = fleet["transporters"] - _to_int(base_snapshot.get("free_transporters"), 0)
        delta_freighters = fleet["freighters"] - _to_int(base_snapshot.get("free_freighters"), 0)
        if not delta_transporters and not delta_freighters:
            return
        try:
            self.hub.patch_snapshot_ships(
                game_account_id, delta_transporters=delta_transporters, delta_freighters=delta_freighters,
            )
        except Exception as exc:
            self.log(job_id, "warn", f"Não foi possível corrigir a contagem de navios no snapshot: {exc}")

    def _route_entries_from_allocations(
        self,
        allocations: dict[tuple[str, str], dict[str, Any]],
        *,
        planned_cities: list[dict[str, Any]],
        useful_transfer_min: int,
    ) -> list[dict[str, Any]]:
        route_entries: list[dict[str, Any]] = []
        known_city_ids = {str(city.get("id")) for city in planned_cities}
        for route in allocations.values():
            if route["from_city"] not in known_city_ids or route["to_city"] not in known_city_ids:
                continue
            total = int(route["total"])
            if total < useful_transfer_min and not route["critical"]:
                continue
            route_entries.append(
                {
                    **route,
                    "resources": {key: int(value) for key, value in route["resources"].items() if int(value) > 0},
                    "total": total,
                    "critical": bool(route["critical"]),
                }
            )
        return route_entries

    @staticmethod
    def _next_dispatch_delay(cumulative: float, dispatches_made: int, enabled: bool) -> float:
        """N-44: cumulative delay (seconds) to use before the NEXT fleet dispatch.

        The first dispatch in a cycle (``dispatches_made == 0``) always goes out
        immediately. Each one after that adds a random amount on top of the running
        total, drawn from a window that widens with how many dispatches already went
        out this cycle (``random.uniform(5*n, 40*n)``) — e.g. dispatch #2 adds
        5-40s, #3 adds another 10-80s on top of that, and so on. Disabled (or the
        first dispatch) returns ``cumulative`` unchanged.
        """
        if not enabled or dispatches_made == 0:
            return cumulative
        return cumulative + random.uniform(5 * dispatches_made, 40 * dispatches_made)

    def _choose_next_distribution_check(
        self,
        cities: list[dict[str, Any]],
        *,
        selected_resources: list[str],
        minimum_stock: int,
        actions_spawned: int,
        min_recheck_seconds: int,
        max_recheck_seconds: int,
    ) -> int:
        candidates = [max_recheck_seconds]

        for city in cities:
            for resource in selected_resources:
                amount = _resource_amount(city, resource)
                net = _resource_net_per_hour(city, resource)
                if net >= 0 or amount <= minimum_stock:
                    continue
                seconds_to_minimum = int(max(0.0, ((amount - minimum_stock) / max(1.0, abs(net))) * 3600.0))
                if seconds_to_minimum <= 0:
                    candidates.append(min_recheck_seconds)
                else:
                    candidates.append(max(min_recheck_seconds, seconds_to_minimum - 3600))

        if actions_spawned > 0:
            candidates.append(min_recheck_seconds)

        chosen = min(candidates)
        return max(min_recheck_seconds, min(max_recheck_seconds, chosen))

    def _get_active_transport_entries(self, job_id: str) -> list[dict[str, Any]]:
        try:
            payload = self.hub.get_transport_support(job_id)
        except Exception as exc:
            self.log(job_id, "warn", f"Falha ao buscar transportes ativos da cadeia: {exc}")
            return []
        raw_entries = payload.get("entries") if isinstance(payload, dict) else []
        entries: list[dict[str, Any]] = []
        if not isinstance(raw_entries, list):
            return entries
        for raw in raw_entries:
            if not isinstance(raw, dict):
                continue
            resources = raw.get("resources") if isinstance(raw.get("resources"), dict) else {}
            normalized = {
                "job_id": str(raw.get("job_id") or ""),
                "status": str(raw.get("status") or ""),
                "monitor_mode": str(raw.get("monitor_mode") or ""),
                "from_city": str(raw.get("from_city") or ""),
                "to_city": str(raw.get("to_city") or ""),
                "use_freighters": bool(raw.get("use_freighters")),
                "scheduled_for": str(raw.get("scheduled_for") or ""),
                "eta_total_seconds": _to_int(raw.get("eta_total_seconds"), 0, 0),
                "resources": {name: _to_int(resources.get(name), 0, 0) for name in RESOURCE_ORDER},
            }
            if normalized["from_city"] and normalized["to_city"] and any(normalized["resources"].values()):
                entries.append(normalized)
        return entries

    def _subtract_active_transport_support(
        self,
        entries: list[dict[str, Any]],
        *,
        from_city: str,
        to_city: str,
        use_freighters: bool,
        resources: dict[str, int],
    ) -> tuple[dict[str, int], dict[str, int]]:
        remaining = {name: max(0, _to_int(resources.get(name), 0, 0)) for name in RESOURCE_ORDER}
        covered = {name: 0 for name in RESOURCE_ORDER}
        if not any(remaining.values()):
            return {}, {}
        for entry in entries:
            if str(entry.get("from_city") or "") != from_city:
                continue
            if str(entry.get("to_city") or "") != to_city:
                continue
            if bool(entry.get("use_freighters")) != bool(use_freighters):
                continue
            entry_resources = entry.get("resources") if isinstance(entry.get("resources"), dict) else {}
            for name in RESOURCE_ORDER:
                need = int(remaining.get(name, 0) or 0)
                available = max(0, _to_int(entry_resources.get(name), 0, 0))
                if need <= 0 or available <= 0:
                    continue
                used = min(need, available)
                remaining[name] = need - used
                covered[name] += used
                entry_resources[name] = available - used
            entry["resources"] = entry_resources
            if not any(remaining.values()):
                break
        return (
            {name: amount for name, amount in remaining.items() if amount > 0},
            {name: amount for name, amount in covered.items() if amount > 0},
        )

    def _choose_next_transport_followup_delay(self, entries: list[dict[str, Any]]) -> int | None:
        delays: list[int] = []
        for entry in entries:
            scheduled_delay = _seconds_until(entry.get("scheduled_for"))
            if scheduled_delay is not None and scheduled_delay > 0:
                delays.append(scheduled_delay)
                continue
            eta_delay = _to_int(entry.get("eta_total_seconds"), 0, 0)
            if eta_delay > 0:
                delays.append(eta_delay)
        if not delays:
            return None
        return min(delays)

    def _get_snapshot(self, job_id: str, game_account_id: str) -> dict[str, Any] | None:
        try:
            snapshot = self.hub.get_snapshot(game_account_id=game_account_id)
            give_back_finished(snapshot)
            return snapshot
        except Exception as exc:
            self.log(job_id, "warn", f"Falha ao buscar snapshot atual: {exc}")
            return None

    def _get_construction_reservations(
        self,
        job_id: str,
        game_account_id: str,
        city_ids: list[str],
    ) -> dict[str, dict[str, int]]:
        try:
            payload = self.hub.get_construction_reservations(
                game_account_id=game_account_id,
                city_ids=city_ids,
            )
        except Exception as exc:
            self.log(job_id, "warn", f"Falha ao buscar reservas de construcao: {exc}")
            return {}
        return _normalize_reserved_map((payload or {}).get("reservations"))

    def _ensure_status_refresh(self, job_id: str, game_account_id: str | None = None) -> None:
        try:
            self.ensure_status_refresh(job_id, game_account_id=game_account_id)
        except LoginCooldownActive:
            raise
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel solicitar check_status: {exc}")


@register_runner(22)
class CollectResourcesRunner(BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]

        self.log(jid, "info", f"Collecting resources for account {aid}")
        try:
            client = self.get_game_session(aid)
            self.save_game_session(aid, client)
            self.log(jid, "info", "Resource collection complete")
            return RunnerResult(success=True, reschedule_seconds=COLLECT_INTERVAL)
        except Exception as exc:
            self.log(jid, "error", f"Collect resources failed: {exc}")
            return RunnerResult(
                success=False,
                reschedule_seconds=COLLECT_INTERVAL,
                data={"error": str(exc)},
            )


@register_runner(23)
class ModifyProductionRunner(BaseRunner):
    """Adjust sawmill and luxury worker allocation for one or more cities."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs", {})

        city_ids = self._resolve_city_ids(inputs)
        if not city_ids:
            self.log(jid, "error", "Nenhuma cidade informada para alterar producao")
            return RunnerResult(success=False, data={"error": "missing_city_id"})

        snapshot_city_map: dict[str, dict[str, Any]] = {}
        if ga_id:
            snapshot = self.get_snapshot(jid, ga_id)
            snapshot_cities = _as_city_list((snapshot or {}).get("cities"))
            snapshot_city_map = {
                str(city.get("id") or "").strip(): city
                for city in snapshot_cities
                if str(city.get("id") or "").strip()
            }

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        sawmill_raw = str(inputs.get("sawmill_percent", "100")).strip()
        luxury_raw = str(inputs.get("luxury_percent", "100")).strip()
        # N-139: a percentage per luxury good ("1" wine, "2" marble, "3" crystal, "4" sulfur); each city takes the
        # one of the good it produces, the general one when its good has none
        luxury_by_type = {
            str(kind).strip(): str(value).strip()
            for kind, value in (inputs.get("luxury_percent_by_type") or {}).items()
            if str(value).strip() not in ("", "None")
        }

        # N-42: multi-city jobs used to run in a single all-or-nothing burst — one
        # city failing a verification (e.g. a transient island-level rate limit)
        # aborted the whole job, leaving already-applied cities applied, the rest
        # never attempted, and a retry redoing everyone from scratch. Now each city
        # gets its own try/except (one retry after a short pause before giving up
        # on it) plus a humanized pause between cities, and the job only fails if
        # EVERY city failed — a partial result is a warning with per-city detail.
        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        except Exception as exc:
            self.log(jid, "error", f"Alterar producao falhou: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

        updated: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for index, city_id in enumerate(city_ids):
            if index > 0:
                time.sleep(random.uniform(2, 5))

            last_exc: Exception | None = None
            for attempt in (1, 2):
                try:
                    updated.append(
                        self._apply_one_city(
                            jid, client, city_id,
                            sawmill_raw=sawmill_raw, luxury_raw=luxury_raw,
                            snapshot_city_map=snapshot_city_map, luxury_by_type=luxury_by_type,
                        )
                    )
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if isinstance(exc, ProductionViewError):
                        break
                    if attempt == 1:
                        self.log(
                            jid, "warn",
                            f"Falha ao ajustar producao em {city_id} (tentativa 1/2): {exc}. "
                            f"Retentando em ~10s (rate limit costuma dissipar).",
                        )
                        time.sleep(10 + random.uniform(0, 3))

            if last_exc is not None:
                detail = "sem repetir a tentativa" if isinstance(last_exc, ProductionViewError) else "apos retry"
                self.log(jid, "error", f"Alterar producao falhou em {city_id} {detail}: {last_exc}")
                failed.append({"city_id": city_id, "error": str(last_exc)})

        if ga_id:
            self.save_game_client(ga_id, client)

        if not updated:
            return RunnerResult(
                success=False,
                data={"error": "Nenhuma cidade teve a producao ajustada.", "cities": updated, "failed_cities": failed},
            )
        if failed:
            self.log(
                jid, "warn",
                f"Producao ajustada parcialmente: {len(updated)} ok, {len(failed)} falharam "
                f"({', '.join(str(f['city_id']) for f in failed)}).",
            )
        return RunnerResult(success=True, data={"cities": updated, "failed_cities": failed})

    def _apply_one_city(
        self,
        jid: str,
        client,
        city_id: str,
        *,
        sawmill_raw: str,
        luxury_raw: str,
        snapshot_city_map: dict[str, dict[str, Any]],
        luxury_by_type: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Adjust sawmill + luxury workers for a single city. Raises on verification
        failure — the caller (execute()) owns retry/partial-result policy (N-42)."""
        change_current_city(client, city_id)
        # fetch_city_context for island_id and tradegood_type only
        context = fetch_city_context(client, int(city_id))
        island_id = context["island_id"]
        snapshot_city = snapshot_city_map.get(str(city_id).strip()) or {}
        # N-139: the city page often comes without the luxury good; the snapshot knows it
        tradegood_type = self.city_tradegood(snapshot_city, context)
        snapshot_free_citizens = _to_int(snapshot_city.get("free_citizens"), 0, 0)

        # --- Serraria (resource) ---
        # Replicates ikabot: open the island resource view, read slider,
        # then immediately set workers while that view is still "active".
        resource_slider = self._open_view(
            client,
            city_id=city_id,
            island_id=island_id,
            resource_type="resource",
            page_type="resource",
        )
        resource_percent = self._resolve_target_percent(
            sawmill_raw,
            resource_slider["current_workers"],
            resource_slider["max_workers"],
        )
        requested_resource_workers = self._target_workers(
            resource_slider["max_workers"], resource_percent
        )
        resource_cap_workers = resource_slider["current_workers"] + resource_slider["citizens"]
        resource_workers = min(requested_resource_workers, resource_cap_workers)
        resource_feedback = self._set_workers(
            client,
            city_id=city_id,
            island_id=island_id,
            resource_type="resource",
            page_type="resource",
            workers=resource_workers,
        )
        resource_after = self._open_view(
            client,
            city_id=city_id,
            island_id=island_id,
            resource_type="resource",
            page_type="resource",
        )
        resource_applied_workers = resource_after["current_workers"]
        resource_partial = (
            resource_applied_workers != resource_workers
            and self._is_population_limited_feedback(resource_feedback)
            and resource_applied_workers < resource_workers
        )
        if resource_applied_workers != resource_workers and not resource_partial:
            raise RuntimeError(
                f"serraria nao aplicada em {context['city_name']}: "
                f"esperado={resource_workers} atual={resource_applied_workers} "
                f"feedback={resource_feedback.get('feedback') or []} "
                f"errors={resource_feedback.get('errors') or []}"
            )

        # --- Bem de luxo (tradegood) ---
        try:
            tradegood_slider = self._open_view(
                client,
                city_id=city_id,
                island_id=island_id,
                resource_type="tradegood",
                page_type=tradegood_type,
            )
        except LuxuryResearchRequired:
            # N-278: real game response (Menel, 2026-12-01): changeView contains
            # "Se pesquisar Riqueza..." and updateTemplateData is a string.
            # The sawmill has already been verified: do not repeat it or send tw.
            self.log(jid, "warn", f"{context['city_name']}: serraria ajustada; bem de luxo ignorado porque a pesquisa Riqueza ainda não foi concluída.")
            return {
                "city_id": city_id, "city_name": context["city_name"],
                "resource_percent": resource_percent,
                "resource_requested_workers": requested_resource_workers,
                "resource_workers": resource_applied_workers,
                "resource_applied_percent": self._workers_to_percent(resource_applied_workers, resource_slider["max_workers"]),
                "resource_partial": resource_partial,
                "luxury_status": "research_required", "luxury_skipped": True,
                "luxury_percent": None, "luxury_workers": None,
            }
        luxury_percent = self._resolve_target_percent(
            self.luxury_raw_for(tradegood_type, luxury_raw, luxury_by_type),
            tradegood_slider["current_workers"],
            tradegood_slider["max_workers"],
        )
        requested_luxury_workers = self._target_workers(
            tradegood_slider["max_workers"], luxury_percent
        )
        luxury_cap_workers = tradegood_slider["current_workers"] + tradegood_slider["citizens"]
        luxury_workers = min(requested_luxury_workers, luxury_cap_workers)
        luxury_feedback = self._set_workers(
            client,
            city_id=city_id,
            island_id=island_id,
            resource_type="tradegood",
            page_type=tradegood_type,
            workers=luxury_workers,
        )
        luxury_after = self._open_view(
            client,
            city_id=city_id,
            island_id=island_id,
            resource_type="tradegood",
            page_type=tradegood_type,
        )
        luxury_applied_workers = luxury_after["current_workers"]
        luxury_partial = (
            luxury_applied_workers != luxury_workers
            and self._is_population_limited_feedback(luxury_feedback)
            and luxury_applied_workers < luxury_workers
        )
        if luxury_applied_workers != luxury_workers and not luxury_partial:
            raise RuntimeError(
                f"luxo nao aplicado em {context['city_name']}: "
                f"esperado={luxury_workers} atual={luxury_applied_workers} "
                f"feedback={luxury_feedback.get('feedback') or []} "
                f"errors={luxury_feedback.get('errors') or []}"
            )

        if resource_partial:
            self.log(
                jid,
                "warn",
                (
                    f"Serraria limitada pelo jogo em {context['city_name']}: "
                    f"solicitado={resource_percent}% ({resource_workers}) | "
                    f"aplicado={self._workers_to_percent(resource_applied_workers, resource_slider['max_workers'])}% "
                    f"({resource_applied_workers}/{resource_slider['max_workers']})"
                ),
            )
        elif resource_workers < requested_resource_workers:
            self.log(
                jid,
                "warn",
                (
                    f"Serraria limitada antes do envio em {context['city_name']}: "
                    f"solicitado={resource_percent}% ({requested_resource_workers}) | "
                    f"max_viavel={resource_workers} "
                    f"(atuais={resource_slider['current_workers']} + livres={resource_slider['citizens']})"
                ),
            )
        if luxury_partial:
            self.log(
                jid,
                "warn",
                (
                    f"Luxo limitado pelo jogo em {context['city_name']}: "
                    f"solicitado={luxury_percent}% ({luxury_workers}) | "
                    f"aplicado={self._workers_to_percent(luxury_applied_workers, tradegood_slider['max_workers'])}% "
                    f"({luxury_applied_workers}/{tradegood_slider['max_workers']})"
                ),
            )
        elif luxury_workers < requested_luxury_workers:
            self.log(
                jid,
                "warn",
                (
                    f"Luxo limitado antes do envio em {context['city_name']}: "
                    f"solicitado={luxury_percent}% ({requested_luxury_workers}) | "
                    f"max_viavel={luxury_workers} "
                    f"(atuais={tradegood_slider['current_workers']} + livres={tradegood_slider['citizens']})"
                ),
            )

        self.log(
            jid,
            "info",
            (
                f"Producao ajustada: {context['city_name']} | serraria={resource_percent}% "
                f"({resource_applied_workers}/{resource_slider['max_workers']}) | "
                f"luxo({ {'1': 'vinho', '2': 'marmore', '3': 'cristal', '4': 'enxofre'}.get(tradegood_type, tradegood_type)})="
                f"{luxury_percent}% ({luxury_applied_workers}/{tradegood_slider['max_workers']}) | "
                f"cidadaos={{resource:header={resource_slider['header_citizens']},template={resource_slider['template_citizens']},usado={resource_slider['citizens']}; "
                f"luxo:header={tradegood_slider['header_citizens']},template={tradegood_slider['template_citizens']},usado={tradegood_slider['citizens']}}} | "
                f"snapshot={snapshot_free_citizens}"
            ),
        )
        return {
            "city_id": city_id,
            "city_name": context["city_name"],
            "resource_percent": resource_percent,
            "resource_requested_workers": requested_resource_workers,
            "resource_workers": resource_applied_workers,
            "resource_applied_percent": self._workers_to_percent(
                resource_applied_workers, resource_slider["max_workers"]
            ),
            "resource_partial": resource_partial,
            "luxury_percent": luxury_percent,
            "luxury_requested_workers": requested_luxury_workers,
            "luxury_workers": luxury_applied_workers,
            "luxury_applied_percent": self._workers_to_percent(
                luxury_applied_workers, tradegood_slider["max_workers"]
            ),
            "luxury_partial": luxury_partial,
        }

    @staticmethod
    def _resolve_city_ids(inputs: dict[str, Any]) -> list[str]:
        if inputs.get("city_id"):
            return [str(inputs["city_id"])]
        if isinstance(inputs.get("cities"), list):
            return [str(city_id) for city_id in inputs["cities"]]
        return []

    @staticmethod
    def _target_workers(max_workers: int, percent: int) -> int:
        bounded = max(0, min(150, int(percent)))
        return int(max_workers * bounded / 100)

    @staticmethod
    def city_tradegood(snapshot_city: dict, context: dict) -> str:
        """The city's luxury good ("1" wine .. "4" sulfur): the snapshot's, then the city page's, then wine."""
        for value in (snapshot_city.get("produced_tradegood"), snapshot_city.get("tradegood"), context.get("tradegood_type")):
            text = str(value or "").strip()
            if text in ("1", "2", "3", "4"):
                return text
        return "1"

    @staticmethod
    def luxury_raw_for(tradegood_type, luxury_raw: str, luxury_by_type: dict[str, str] | None) -> str:
        """The percentage for the city's own luxury good, or the general one (N-139)."""
        return (luxury_by_type or {}).get(str(tradegood_type or "").strip(), luxury_raw)

    @staticmethod
    def _resolve_target_percent(raw: str, current_workers: int, max_workers: int) -> int:
        mode = str(raw or "").strip().lower()
        if mode in {"preserve", "preserve_current", "current", "manter", "manter_atual"}:
            if max_workers <= 0:
                return 0
            return max(0, min(150, int(round((current_workers / max_workers) * 100))))
        try:
            return max(0, min(150, int(raw)))
        except Exception:
            return 100

    @staticmethod
    def _workers_to_percent(workers: int, max_workers: int) -> int:
        if max_workers <= 0:
            return 0
        return max(0, min(150, int(round((workers / max_workers) * 100))))

    @staticmethod
    def _is_population_limited_feedback(feedback: dict[str, Any]) -> bool:
        texts = [str(item or "").strip().lower() for item in feedback.get("feedback") or []]
        return any("muitas pessoas vivendo" in text for text in texts)

    def _open_view(
        self,
        client,
        *,
        city_id: str,
        island_id: str,
        resource_type: str,
        page_type: str,
    ) -> dict[str, int]:
        """Open the island resource/tradegood view and return slider data.

        Replicates ikabot's fetch step: the game requires the island view to be
        opened immediately before the workerPlan call for the same resource type.
        """
        resp = client._request(
            "POST",
            client._server_url,
            data={
                "view": resource_type,
                "type": page_type,
                "islandId": island_id,
                "cityId": city_id,
                "backgroundView": "island",
                "currentIslandId": island_id,
                "actionRequest": client._action_request,
                "ajax": "1",
            },
            headers=GAME_AJAX_HEADERS,
        )
        payload = resp.json()
        self._update_action_request_from_payload(client, payload)
        template_data = production_template(payload, resource_type)
        slider = template_data["js_ResourceSlider"]["slider"]
        callback = slider.get("callback_data") or {}
        header_data = {}
        if isinstance(payload, list) and len(payload) > 0:
            first = payload[0]
            if (
                isinstance(first, list)
                and len(first) > 1
                and isinstance(first[1], dict)
            ):
                header_data = first[1].get("headerData") or {}
        current_resources = header_data.get("currentResources") or {}
        max_workers = int(slider.get("max_value", callback.get("max_value", 0)) or 0)
        current_workers = int(slider.get("ini_value", callback.get("ini_workers", 0)) or 0)
        header_citizens = _to_int(current_resources.get("citizens"), 0, 0)
        template_citizens = _to_int(
            template_data.get("valueCitizens", callback.get("ini_citizens", callback.get("startCitizens", 0))),
            0,
            0,
        )
        citizens = _to_int(
            header_citizens or template_citizens,
            0,
            0,
        )
        return {
            "max_workers": max_workers,
            "current_workers": current_workers,
            "citizens": citizens,
            "header_citizens": header_citizens,
            "template_citizens": template_citizens,
        }

    def _set_workers(
        self,
        client,
        *,
        city_id: str,
        island_id: str,
        resource_type: str,
        page_type: str,
        workers: int,
    ) -> dict[str, Any]:
        worker_key = "rw" if resource_type == "resource" else "tw"
        resp = client._request(
            "POST",
            client._server_url,
            data={
                "action": "IslandScreen",
                "function": "workerPlan",
                "cityId": city_id,
                "islandId": island_id,
                "type": resource_type,
                "screen": resource_type,
                "backgroundView": "island",
                "currentCityId": city_id,
                "currentIslandId": island_id,
                "templateView": resource_type,
                "pageType": page_type,
                worker_key: workers,
                "actionRequest": client._action_request,
                "ajax": "1",
            },
            headers=GAME_AJAX_HEADERS,
        )
        payload = resp.json()
        self._update_action_request_from_payload(client, payload)
        return self._extract_worker_plan_feedback(payload)

    @staticmethod
    def _update_action_request_from_payload(client, payload: Any) -> None:
        if not isinstance(payload, list):
            return
        for item in payload:
            if not isinstance(item, list) or len(item) < 2:
                continue
            if item[0] != "updateGlobalData" or not isinstance(item[1], dict):
                continue
            token = str(item[1].get("actionRequest") or "").strip()
            if token:
                client._action_request = token
                return

    @staticmethod
    def _extract_worker_plan_feedback(payload: Any) -> dict[str, Any]:
        result: dict[str, Any] = {"feedback": [], "errors": []}
        if not isinstance(payload, list):
            return result
        for item in payload:
            if not isinstance(item, list) or len(item) < 2:
                continue
            if item[0] == "provideFeedback" and isinstance(item[1], list):
                for entry in item[1]:
                    if isinstance(entry, dict):
                        result["feedback"].append(str(entry.get("text") or "").strip())
            elif item[0] == "error" and item[1]:
                result["errors"].append(str(item[1]).strip())
        return result


@register_runner(24)
class DumpWarehouseRunner(BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]

        self.log(jid, "info", f"Dumping warehouse for account {aid}")
        try:
            client = self.get_game_session(aid)
            self.save_game_session(aid, client)
            self.log(jid, "info", "Warehouse dump complete")
            return RunnerResult(success=True)
        except Exception as exc:
            self.log(jid, "error", f"Dump warehouse failed: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})
