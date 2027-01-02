"""
View: Game dashboard — overview of all game accounts with snapshot KPIs.

Shows real game data from AccountSnapshot: cities, resources, buildings,
production rates, gold, transporters, military, and resource projections.
"""

import json
import logging
from datetime import datetime
from typing import Any

from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Prefetch
from django.core.cache import cache
from django.http import JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView

from apps.game.services.attacks import summary as attack_summary
from apps.accounts.avatars import avatar_url, initials
from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshotHistory
from apps.game.services.dashboard_cache import get_dashboard_cache_key
from apps.game.services.kpi_history import build_history_map, clean_period, score_parts
from apps.game.services.gold import gold_flow, gold_income, net_gold_income
from apps.game.services.vacation import read_vacation_state
from apps.game.services.transit import units_in_transit
from apps.game.services.workshop import unit_cards, workshop_reservations
from apps.game.services.movements import account_movements, add_job_sends, decorate, link_hostile_players, merge_routes, movement_routes
from apps.jobs.models import ConstructionResourceReservation, Job
from apps.jobs.services.construction_preview import construction_window, plan_support_in_transit, window_label
from apps.jobs.services.eligibility import enabled_game_accounts

logger = logging.getLogger(__name__)

_DASHBOARD_CACHE_TTL = 60  # seconds


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = "game/dashboard.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        cache_key = get_dashboard_cache_key(self.request.user.pk, getattr(getattr(self.request, "organization", None), "pk", None))
        cached = cache.get(cache_key)
        if cached is not None:
            ctx.update(cached)
            ctx["now_epoch"] = int(timezone.now().timestamp())
            return self._with_card_prefs(ctx)

        payload = self.build(self.accounts_with(GameAccount.objects.filter(enabled_game_accounts())))
        cache.set(cache_key, payload, _DASHBOARD_CACHE_TTL)
        ctx.update(payload)
        return self._with_card_prefs(ctx)

    @staticmethod
    def accounts_with(game_accounts):
        return (
            Account.objects
            .filter(active=True)
            .select_related("node")
            .prefetch_related(
                Prefetch(
                    "game_accounts",
                    queryset=game_accounts.select_related("snapshot"),
                    to_attr="active_game_accounts",
                ),
            )
            .order_by("label")
        )

    def build(self, accounts) -> dict:
        """The panel's numbers of these accounts, the same for everyone who sees them."""
        ctx = {}
        accounts = list(accounts)

        game_account_ids = [
            ga.pk
            for acct in accounts
            for ga in getattr(acct, "active_game_accounts", [])
        ]
        construction_reservations: dict[str, dict[str, dict[str, dict[str, int]]]] = {}
        if game_account_ids:
            for reservation in ConstructionResourceReservation.objects.filter(
                game_account_id__in=game_account_ids,
                status="active",
            ):
                ga_bucket = construction_reservations.setdefault(str(reservation.game_account_id), {})
                city_bucket = ga_bucket.setdefault(str(reservation.city_id), {})
                resource_bucket = city_bucket.setdefault(
                    str(reservation.resource),
                    {"reserved_local": 0, "shortfall": 0},
                )
                resource_bucket["reserved_local"] += _si(reservation.reserved_local_amount)
                resource_bucket["shortfall"] += _si(reservation.shortfall_amount)
        workshop_holds = workshop_reservations(game_account_ids)   # N-347: crystal held for the Workshop
        # N-309: the active construction plan of each account — which work the reservation is for and what
        # the plan still costs until the end (information only, not held)
        plan_steps_by_ga: dict[str, list] = {}
        plan_root_by_ga: dict[str, str] = {}
        plan_window_by_ga: dict[str, dict] = {}
        if game_account_ids:
            for ga_id, raw_inputs, plan_pk, plan_root in (
                    Job.objects.filter(game_account_id__in=game_account_ids, action_code=1002,
                                       status__in=["queued", "scheduled", "running"])
                    .order_by("-created_at").values_list("game_account_id", "inputs_json", "pk", "root_job_id")):
                if str(ga_id) in plan_steps_by_ga:
                    continue
                try:
                    plan_inputs = json.loads(raw_inputs or "{}")
                    steps = plan_inputs.get("construction_plan_steps")
                except (TypeError, ValueError, AttributeError):
                    steps = None
                if isinstance(steps, list) and steps:
                    plan_steps_by_ga[str(ga_id)] = steps
                    plan_root_by_ga[str(ga_id)] = str(plan_root or plan_pk)
                    plan_window_by_ga[str(ga_id)] = plan_inputs.get("window_steps")
        # N-313: what each plan sent and hasn't arrived yet, per city
        try:
            plan_transit = plan_support_in_transit(list(plan_root_by_ga.values()))
        except Exception:
            logger.exception("construction plan transit failed")
            plan_transit = {}

        total_gold = 0
        total_cities = 0
        total_resources = 0
        total_troops = 0
        total_ships = 0
        # N-378: the merchant ships each character's raids keep (Movimentos)
        from apps.jobs.services.raid_ships import active_raids, colony_ships, ship_plan, target_names
        raids_by_ga = active_raids([str(pk) for pk in game_account_ids]) if game_account_ids else {}
        colony_by_ga = colony_ships(game_account_ids) if game_account_ids else {}
        # N-434: Poseidon in Movimentos — what is going to leave, what already left with it and what it saved
        from apps.game.services import sea_windows
        sea = sea_windows.for_panel(game_account_ids) if game_account_ids else None
        total_income = 0
        total_score = 0
        account_cards = []
        resource_modal_data = []
        city_options: dict[str, set[str]] = {}

        for acct in accounts:
            game_accounts = getattr(acct, "active_game_accounts", [])
            for ga in game_accounts:
                snapshot = getattr(ga, "snapshot", None)
                base = snapshot.base_snapshot if snapshot else {}
                raw_cities = snapshot.cities if snapshot else []
                military = snapshot.military if snapshot else {}
                ga_reservations = construction_reservations.get(str(ga.pk), {})

                if isinstance(raw_cities, dict):
                    city_list = raw_cities.get("cities", [])
                elif isinstance(raw_cities, list):
                    city_list = raw_cities
                else:
                    city_list = []
                try:
                    ga_plan = construction_window(plan_steps_by_ga.get(str(ga.pk)) or [], city_list,
                                                  told=plan_window_by_ga.get(str(ga.pk)))
                except Exception:   # a malformed plan must not take the panel down
                    logger.exception("construction window failed for %s", ga.pk)
                    ga_plan = {}

                # --- Cities ---
                enriched_cities = []
                acct_resources = 0
                totals = {"wood": 0, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}
                total_buildings = 0
                for city in city_list:
                    if not isinstance(city, dict):
                        continue
                    city = _annotate_building_remaining(city)
                    wood = _si(city.get("wood"))
                    wine = _si(city.get("wine"))
                    marble = _si(city.get("marble"))
                    crystal = _si(city.get("crystal"))
                    sulfur = _si(city.get("sulfur"))
                    city_total = wood + wine + marble + crystal + sulfur
                    acct_resources += city_total
                    cap = _si(city.get("warehouse_capacity"))
                    wine_cons = _si(city.get("wine_consumption"))
                    wine_cons_gross = _si(city.get("wine_consumption_gross"))
                    wine_savings = _si(city.get("wine_savings"))

                    for k in ("wood", "wine", "marble", "crystal", "sulfur"):
                        totals[k] += locals()[k]

                    buildings = city.get("buildings", [])
                    building_count = sum(
                        1 for b in buildings
                        if isinstance(b, dict) and b.get("building") and b["building"] != "empty"
                    )
                    upgrading_count = sum(
                        1 for b in buildings
                        if isinstance(b, dict) and b.get("is_upgrading")
                    )
                    total_buildings += building_count
                    city_construction_end_at = 0
                    for b in buildings:
                        if isinstance(b, dict) and b.get("is_upgrading"):
                            _end = _si(b.get("construction_end_at"), 0)
                            if _end > city_construction_end_at:
                                city_construction_end_at = _end

                    # Resource projection: hours until wine runs out
                    # wine_cons from city HTML may be 0; we compute per-city share below
                    wine_hours = None

                    cap_pct = round(city_total / cap * 100) if cap > 0 else 0

                    # Hours to fill warehouse (approximate: remaining space / avg production)
                    fill_hours = None
                    remaining_cap = cap - city_total if cap > 0 else 0
                    # We'll compute this after we know total production

                    enriched_cities.append({
                        **city,
                        "wood": wood, "wine": wine, "marble": marble,
                        "crystal": crystal, "sulfur": sulfur,
                        "resource_total": city_total,
                        "building_count": building_count,
                        "upgrading_count": upgrading_count,
                        "warehouse_capacity": cap,
                        "remaining_cap": remaining_cap,
                        "cap_pct": cap_pct,
                        "wine_consumption": wine_cons,
                        "wine_consumption_gross": wine_cons_gross,
                        "wine_savings": wine_savings,
                        "wine_hours": wine_hours,
                        "population": _si(city.get("population")),
                        "construction_end_at": city_construction_end_at,
                        "construction_reserved": ga_reservations.get(str(city.get("id") or ""), {}),
                        "workshop_reserved": workshop_holds.get(str(ga.pk), {}).get(str(city.get("id") or ""), {}),
                        "construction_plan": ga_plan.get(str(city.get("id") or ""), {}),
                        "construction_transit": (plan_transit.get(plan_root_by_ga.get(str(ga.pk), ""), {})
                                                 .get(str(city.get("id") or ""), {})),
                        "quick_build": _quick_build_options(city),
                    })
                    city_name = str(city.get("name") or "").strip()
                    if city_name:
                        city_options.setdefault(city_name, set()).add(str(ga.pk))

                # --- Resource projections ---
                # Production rates from Ikariam API are per-second; convert to per-hour
                res_prod = round(_sf(base.get("resource_production")) * 3600)
                tg_prod = round(_sf(base.get("tradegood_production")) * 3600)
                city_wine_spend = sum(_si(city.get("wine_consumption")) for city in enriched_cities)
                wine_spend = city_wine_spend or _si(base.get("wine_spendings"))  # already per-hour

                resource_projections = _build_city_resource_projections(
                    enriched_cities,
                    wood_production_per_hour=res_prod,
                    tradegood_production_per_hour=tg_prod,
                    global_wine_spendings=wine_spend,
                    snapshot_updated_at=snapshot.updated_at if snapshot else None,
                )

                # Compute wine projection using actual per-city net rates
                # (only wine-producing cities contribute production; all consume)
                net_wine_rate = 0.0
                for city_proj in resource_projections.values():
                    for res in city_proj.get("resources", []):
                        if res.get("key") == "wine":
                            net_wine_rate += res.get("net_hour", 0)
                            break
                net_wine_rate = round(net_wine_rate, 1)

                total_wine_stock = totals["wine"]
                total_wine_hours = None
                if wine_spend > 0 and total_wine_stock > 0:
                    if net_wine_rate < 0:
                        total_wine_hours = int(round(total_wine_stock / abs(net_wine_rate)))

                for ec in enriched_cities:
                    city_projection = resource_projections.get(_si(ec.get("id"), default=-1), {})
                    reserved_map = ec.get("construction_reserved") if isinstance(ec.get("construction_reserved"), dict) else {}
                    city_plan = ec.get("construction_plan") if isinstance(ec.get("construction_plan"), dict) else {}
                    plan_label = window_label(city_plan.get("parts") or [])
                    resources_with_reservations = []
                    for res in city_projection.get("resources", []):
                        # reservations and plans keep crystal as "glas"
                        store_key = "glas" if res.get("key") == "crystal" else str(res.get("key") or "")
                        reservation = reserved_map.get(store_key) if isinstance(reserved_map, dict) else None
                        reservation = reservation if isinstance(reservation, dict) else {}
                        held = _si(reservation.get("reserved_local"))
                        missing = _si(reservation.get("shortfall"))
                        window_cost = _si((city_plan.get("cost") or {}).get(store_key))
                        en_route = _si((ec.get("construction_transit") or {}).get(store_key))
                        if window_cost > 0:
                            # N-313: read now, so it adds up with "No armazém" and the routes: held = what the city
                            # has, up to the two levels; on its way = the plan's transports; missing = the rest
                            stock = max(0, _si(res.get("current")))
                            held = min(window_cost, stock)
                            missing = max(0, window_cost - stock - en_route)
                        # N-347: the Workshop's crystal comes after the work's -- held from what is left in the city
                        workshop = ec.get("workshop_reserved") or {}
                        workshop_cost = _si(workshop.get("crystal")) if store_key == "glas" else 0
                        workshop_held = min(workshop_cost, max(0, _si(res.get("current")) - held)) if workshop_cost else 0
                        resources_with_reservations.append({
                            **res,
                            "workshop_reserved_local": workshop_held,
                            "workshop_reserved_shortfall": workshop_cost - workshop_held,
                            "workshop_en_route": 0,
                            "workshop_label": str(workshop.get("label") or "") if workshop_cost else "",
                            "construction_reserved_local": held,
                            "construction_reserved_shortfall": missing,
                            "construction_label": plan_label if (reservation or window_cost) else "",
                            "construction_plan_remaining": _si((city_plan.get("remaining") or {}).get(store_key)),
                            "construction_en_route": en_route if (reservation or window_cost) else 0,
                        })
                    city_projection["resources"] = resources_with_reservations
                    ec["resource_projections"] = city_projection.get("resources", [])
                    ec["cap_resource"] = city_projection.get("cap_resource")
                    ec["cap_pct"] = city_projection.get("cap_pct", ec.get("cap_pct", 0))
                    ec["fill_hours"] = city_projection.get("fill_hours")

                    # Wine hours for this city: use per-city wine net rate
                    wine_res = None
                    for res in ec["resource_projections"]:
                        if res.get("key") == "wine":
                            wine_res = res
                            break
                    city_wine_net = wine_res.get("net_hour", 0) if wine_res else 0
                    if city_wine_net < 0 and ec["wine"] > 0:
                        ec["wine_hours"] = round(ec["wine"] / abs(city_wine_net), 1)
                    else:
                        ec["wine_hours"] = None

                # --- Transportes em rota (jobs action=2 scheduled com sent_resources) ---
                import time as _time_now
                from apps.jobs.models import Job as _Job
                import json as _json
                now_ts = int(_time_now.time())
                # {to_city: {res_key: {from_city: {amount, arrival_ts}}}}
                # Aggregate multiple transports from same origin into one entry
                transit_raw: dict = {}
                job_sends: list = []          # N-294: the same sends, one per job, for the Movimentos tab
                active_transports = list(_Job.objects.filter(
                    game_account=ga, action_code=2, status="scheduled"
                ).values_list("id", "inputs_json", "root_job_id", "source_job_id"))
                # N-294: the job each transport came from — the first of its chain (an automation such as Distribuir
                # Recursos, or the send itself), not the follow-up that waits for the arrival
                from core.actions import ACTION_CATALOG as _CATALOG
                _origin_pk = {pk: root or source or pk for pk, _r, root, source in active_transports}
                _origin_codes = dict(_Job.objects.filter(id__in=set(_origin_pk.values())).values_list("id", "action_code"))
                for job_pk, raw, _root, _source in active_transports:
                    try:
                        inp = _json.loads(raw or "{}")
                        sent = inp.get("sent_resources") or {}
                        sent_at = int(inp.get("sent_at_ts") or 0)
                        eta_total = int(inp.get("eta_total_seconds") or 0)
                        to_city = str(inp.get("to_city") or "").strip()
                        from_city = str(inp.get("from_city") or inp.get("from_city_name") or "?")
                        from_name = str(inp.get("from_city_name") or from_city or "?")
                        if not sent or not to_city or not sent_at:
                            continue
                        arrival_ts = sent_at + eta_total
                        origin_pk = _origin_pk[job_pk] if _origin_pk[job_pk] in _origin_codes else job_pk
                        job_label = str((_CATALOG.get(_origin_codes.get(origin_pk, 2)) or {}).get("name") or "Transportar")
                        job_sends.append({"from_name": from_name, "from_city": str(inp.get("from_city") or ""), "to_city": to_city,
                                          "to_name": str(inp.get("to_city_name") or ""), "cargo": sent, "arrival_ts": arrival_ts,
                                          "job_url": reverse("jobs:job-detail", args=[origin_pk]), "job_label": job_label})
                        for res_key, amount in sent.items():
                            amount = int(amount or 0)
                            if amount <= 0:
                                continue
                            city_res = transit_raw.setdefault(to_city, {}).setdefault(res_key, {})
                            if from_city in city_res:
                                # Same origin → keep latest arrival (highest arrival_ts)
                                if arrival_ts > city_res[from_city]["arrival_ts"]:
                                    city_res[from_city]["amount"] += amount
                                    city_res[from_city]["arrival_ts"] = arrival_ts
                                else:
                                    city_res[from_city]["amount"] += amount
                            else:
                                city_res[from_city] = {
                                    "from_name": from_name,
                                    "amount": amount,
                                    "arrival_ts": arrival_ts,
                                }
                    except Exception:
                        continue

                # Convert to list format expected by template
                transit_by_city: dict = {}
                for to_city, res_map in transit_raw.items():
                    for res_key, from_map in res_map.items():
                        routes = [
                            {"from_name": v["from_name"], "amount": v["amount"],
                             "arrival_ts": v["arrival_ts"]}
                            for v in from_map.values()
                        ]
                        transit_by_city.setdefault(to_city, {})[res_key] = routes

                # N-294: what the military advisor reading shows on its way to each city (transports of one's own
                # and of others, e.g. a market buyer's ships) joins the routes; a job route of the same origin,
                # resource and city is the same transport, so the reading's one stays
                moves = account_movements(snapshot.movements if snapshot else {}, [city.get("id") for city in enriched_cities])
                if raids_by_ga.get(str(ga.pk)) or colony_by_ga.get(str(ga.pk)):
                    plan = ship_plan(base or {}, raids_by_ga.get(str(ga.pk)) or [], movements=snapshot.movements if snapshot else None,
                                     colony=colony_by_ga.get(str(ga.pk), 0))
                    labels = target_names(ga.server_id, [r["target"] for r in plan["raids"]])
                    loading = {row["target"]["city_id"] for row in moves["military"] + moves["transports"]
                               if row["kind"] == "plunder" and row["tone"] == "load" and row["returning"]}
                    plan["rows"] = [{"name": labels.get(r["target"], r["target"]), "share": plan["share"],
                                     "loading": r["target"] in loading,
                                     "at_sea": min(plan["share"], r["ships_out"]) if r["ships_out"] else 0,
                                     "ships_out": r["ships_out"]} for r in plan["raids"]]
                    plan["kept"] = plan["share"] * len(plan["raids"]) + plan["reserve"] + plan["colony"]
                    moves["raid_ships"] = plan
                if sea and snapshot:
                    moves["sea"] = sea.block(ga, acct, snapshot, moves)
                link_hostile_players(moves, ga.server_id)
                add_job_sends(moves, job_sends, {str(c.get("id")): str(c.get("name") or "") for c in enriched_cities})
                decorate(moves, {str(c.get("id")): (str(c.get("name") or ""), _si(c.get("x")), _si(c.get("y")))
                                 for c in enriched_cities}, ga.server_id)
                for to_city, res_map in movement_routes(moves).items():
                    for res_key, routes in res_map.items():
                        jobs = transit_by_city.get(to_city, {}).get(res_key, [])
                        transit_by_city.setdefault(to_city, {})[res_key] = merge_routes(routes, jobs)

                # Inject into resource_projections
                for ec in enriched_cities:
                    city_id_str = str(ec.get("id") or "")
                    city_transit = transit_by_city.get(city_id_str, {})
                    for res in ec.get("resource_projections", []):
                        routes = city_transit.get(res.get("key") or "", [])
                        res["in_transit_total"] = sum(r["amount"] for r in routes)
                        res["in_transit_routes"] = routes
                        if res.get("workshop_reserved_shortfall"):
                            # N-347: what is on its way, beyond the work's share, covers the Workshop's shortfall
                            spare = max(0, res["in_transit_total"] - _si(res.get("construction_en_route")))
                            res["workshop_en_route"] = min(spare, res["workshop_reserved_shortfall"])
                            res["workshop_reserved_shortfall"] -= res["workshop_en_route"]

                near_full_count = sum(1 for city in enriched_cities if _si(city.get("cap_pct")) >= 85)
                wine_risk_count = sum(
                    1 for city in enriched_cities
                    if city.get("wine_hours") is not None and float(city.get("wine_hours") or 0) < 72
                )

                # --- Military ---
                troops_list = []
                ships_list = []
                military_by_city = {}
                troop_total = 0
                ship_total = 0
                if isinstance(military, dict):
                    for name, count in military.get("troops", {}).items():
                        c = _si(count)
                        if c > 0:
                            troops_list.append({"name": name, "count": c})
                            troop_total += c
                    for name, count in military.get("fleet", {}).items():
                        c = _si(count)
                        if c > 0:
                            ships_list.append({"name": name, "count": c})
                            ship_total += c
                    for city_military in military.get("by_city", []):
                        if not isinstance(city_military, dict):
                            continue
                        city_id = _si(city_military.get("city_id"), default=None)
                        if city_id is None:
                            continue
                        city_troops = []
                        city_fleet = []
                        for name, count in _named_units(city_military.get("troops")).items():
                            city_troops.append({"name": name, "count": count})
                        for name, count in _named_units(city_military.get("fleet")).items():
                            city_fleet.append({"name": name, "count": count})
                        military_by_city[city_id] = {
                            "troops": city_troops,
                            "fleet": city_fleet,
                            "troop_total": sum(unit["count"] for unit in city_troops),
                            "fleet_total": sum(unit["count"] for unit in city_fleet),
                            "occupation_forces": city_military.get("occupation_forces") or [],
                            "blockade_forces": city_military.get("blockade_forces") or [],
                        }

                # N-329: what the training jobs last read in each barracks/shipyard queue
                troops_training = _training_by_city(base, "training_queue_troops")
                fleet_training = _training_by_city(base, "training_queue_fleet")

                # N-329: one's own troops and warships on their way, to and from each city and to cities of others
                troop_moves, fleet_moves, away_cities = _military_moves(moves, {str(c.get("id")) for c in enriched_cities})

                for ec in enriched_cities:
                    city_military = military_by_city.get(_si(ec.get("id"), default=-1), {})
                    ec["troop_training"] = troops_training.get(_si(ec.get("id"), default=-1), {})
                    ec["fleet_training"] = fleet_training.get(_si(ec.get("id"), default=-1), {})
                    ec["troop_moves"] = troop_moves.get(str(ec.get("id")), {})
                    ec["fleet_moves"] = fleet_moves.get(str(ec.get("id")), {})
                    ec["troops"] = city_military.get("troops", [])
                    ec["fleet"] = city_military.get("fleet", [])
                    ec["troop_total"] = city_military.get("troop_total", 0)
                    ec["fleet_total"] = city_military.get("fleet_total", 0)
                    ec["troop_map"] = {unit["name"]: unit["count"] for unit in ec["troops"]}
                    ec["fleet_map"] = {unit["name"]: unit["count"] for unit in ec["fleet"]}
                    ec["occupation_forces"] = city_military.get("occupation_forces", [])
                    ec["blockade_forces"] = city_military.get("blockade_forces", [])
                    ec["troop_rows"] = _build_city_military_rows(ec, "troop")
                    ec["fleet_rows"] = _build_city_military_rows(ec, "fleet")

                troop_columns = _build_military_columns(enriched_cities + away_cities, "troop")
                fleet_columns = _build_military_columns(enriched_cities + away_cities, "fleet")
                troop_away = [_away_row(city, "troop", troop_columns) for city in away_cities if city["troop_moves"]]
                fleet_away = [_away_row(city, "fleet", fleet_columns) for city in away_cities if city["fleet_moves"]]

                for ec in enriched_cities:
                    ec["troop_counts"] = [ec["troop_map"].get(name, 0) for name in troop_columns]
                    ec["fleet_counts"] = [ec["fleet_map"].get(name, 0) for name in fleet_columns]
                    for row in ec["troop_rows"]:
                        row["counts"] = [row["unit_map"].get(name, 0) for name in troop_columns]
                        row["cells"] = _military_cells(row, ec["troop_training"], ec["troop_moves"], troop_columns)
                    for row in ec["fleet_rows"]:
                        row["counts"] = [row["unit_map"].get(name, 0) for name in fleet_columns]
                        row["cells"] = _military_cells(row, ec["fleet_training"], ec["fleet_moves"], fleet_columns)

                # N-140: troops and warships on their way are in no garrison — counted apart, and in the totals
                transit = units_in_transit(base)
                garrison_troops, garrison_ships = troop_total, ship_total
                troop_total += transit["troops"]
                ship_total += transit["ships"]

                # --- KPIs ---
                acct_gold = _si(base.get("gold"))
                # N-76: one rule for the net income (see apps.game.services.gold)
                gold_parts = gold_income(base)
                gross_income = gold_parts["receipts"]       # everything that comes in, bonuses included
                upkeep = gold_parts["upkeep"]
                scientists_upkeep = gold_parts["scientists_upkeep"]
                acct_income = gold_parts["net"]
                acct_city_count = len(enriched_cities)

                total_gold += acct_gold
                total_income += acct_income
                total_cities += acct_city_count
                total_resources += acct_resources
                total_troops += troop_total
                total_ships += ship_total
                acct_score = score_parts(base)          # N-306
                total_score += acct_score.get("score", 0)

                _attack_state = base.get("attack_alert_state") or {}
                _hostile = attack_summary(_attack_state)          # N-149: a pirate raid is not an attack
                _under_attack = _hostile["attacks"] > 0 or moves["attacks"] > 0      # N-294: the Movimentos reading too
                _vacation = read_vacation_state(base)
                account_cards.append({
                    "account": acct,
                    "game_account": ga,
                    "game_account_id": str(ga.pk),
                    "snapshot": snapshot,
                    "base": base,
                    "under_attack": _under_attack,
                    "pirate_raids": max(_hostile["pirates"], moves["pirates"]),
                    "attack_hostile_count": max(int(_attack_state.get("hostile_count") or 0), len(moves["hostile"])),
                    "on_vacation": _vacation["active"],
                    "vacation_since": _vacation["since"],
                    "vacation_checked_at": _vacation["checked_at"],
                    "vacation_mandatory_until": _vacation["mandatory_until"],
                    "vacation_mandatory_over": _vacation["mandatory_over"],
                    "gold": acct_gold,
                    "ambrosia": base.get("ambrosia"),                                   # N-326
                    "alliance_tag": str((base.get("alliance") or {}).get("tag") or ""),
                    "player_score": base.get("player_score") or {},
                    "score": acct_score,
                    "income": acct_income,
                    "gold_flow": gold_flow(base),                                       # N-305
                    "gross_income": gross_income,
                    "city_income": gold_parts["income"],
                    "accountant_bonus": gold_parts["accountant_bonus"],
                    "god_bonus": gold_parts["god_bonus"],
                    "upkeep": upkeep,
                    "scientists_upkeep": scientists_upkeep,
                    "free_transporters": _si(base.get("free_transporters")),
                    "max_transporters": _si(base.get("max_transporters")),
                    "free_freighters": _si(base.get("free_freighters")),
                    "max_freighters": _si(base.get("max_freighters")),
                    "resource_production": res_prod,
                    "tradegood_production": tg_prod,
                    "wine_spendings": wine_spend,
                    "net_wine_rate": net_wine_rate,
                    "total_wine_hours": total_wine_hours,
                    "player_name": ga.name or base.get("player_name", ""),
                    "avatar_url": avatar_url(ga),
                    "avatar_initials": initials(ga.name or base.get("player_name", "") or acct.label),
                    "server_id": ga.server_id,
                    "city_count": acct_city_count,
                    "resources": acct_resources,
                    "cities": enriched_cities,
                    "totals": totals,
                    "total_buildings": total_buildings,
                    "troops": troops_list,
                    "ships": ships_list,
                    "troop_total": troop_total,
                    "ship_total": ship_total,
                    "garrison_troops": garrison_troops,
                    "garrison_ships": garrison_ships,
                    "transit": transit,
                    "moves": moves,
                    # the totals are one's own forces: occupiers and blockaders have their own rows, never in the sum
                    "troop_columns": [
                        {"name": name, "total": sum(row["unit_map"].get(name, 0) for city in enriched_cities for row in city.get("troop_rows", []) if row["kind"] == "own"),
                         "training": sum(_training_quantity(city.get("troop_training", {}), name) for city in enriched_cities)}
                        for name in troop_columns
                    ],
                    "fleet_columns": [
                        {"name": name, "total": sum(row["unit_map"].get(name, 0) for city in enriched_cities for row in city.get("fleet_rows", []) if row["kind"] == "own"),
                         "training": sum(_training_quantity(city.get("fleet_training", {}), name) for city in enriched_cities)}
                        for name in fleet_columns
                    ],
                    "troop_away": troop_away,
                    "fleet_away": fleet_away,
                    "unit_cards": unit_cards(base, list(troop_columns) + list(fleet_columns)),   # N-347
                    "troops_training": sum(_training_quantity(city.get("troop_training", {})) for city in enriched_cities),
                    "ships_training": sum(_training_quantity(city.get("fleet_training", {})) for city in enriched_cities),
                    "troop_display_total": sum(row["total"] for city in enriched_cities for row in city.get("troop_rows", []) if row["kind"] == "own"),
                    "fleet_display_total": sum(row["total"] for city in enriched_cities for row in city.get("fleet_rows", []) if row["kind"] == "own"),
                    "is_online": acct.node.is_online if acct.node else False,
                    "snapshot_epoch": int(snapshot.updated_at.timestamp()) if snapshot else None,
                    "city_names": [
                        str(city.get("name") or "").strip()
                        for city in enriched_cities
                        if str(city.get("name") or "").strip()
                    ],
                })
                resource_modal_data.append({
                    "node_id": str(acct.node_id or ""),
                    "account_id": str(acct.pk),
                    "game_account_id": str(ga.pk),
                    "player": ga.name or base.get("player_name", ""),
                    "server_id": ga.server_id,
                    "server_label": ga.server_id,
                    "resources": acct_resources,
                    "totals": totals,
                    "city_count": acct_city_count,
                    "wine_spendings": wine_spend,
                    "net_wine_rate": net_wine_rate,
                    "total_wine_hours": total_wine_hours,
                    "near_full_count": near_full_count,
                    "wine_risk_count": wine_risk_count,
                    "city_names": [
                        str(city.get("name") or "").strip()
                        for city in enriched_cities
                        if str(city.get("name") or "").strip()
                    ],
                    "cities": [
                        {
                            "name": str(city.get("name") or "").strip(),
                            "resource_total": _si(city.get("resource_total")),
                            "cap_pct": _si(city.get("cap_pct")),
                            "fill_hours": city.get("fill_hours"),
                            "cap_key": (city.get("cap_resource") or {}).get("key", ""),
                            "wine_hours": city.get("wine_hours"),
                            "wine": _si(city.get("wine")),
                            "produced_tradegood": _si(city.get("produced_tradegood") or city.get("tradegood")),
                            "x": _si(city.get("x"), default=0),
                            "y": _si(city.get("y"), default=0),
                            # N-307: per resource [key, stock, warehouse limit, net per hour, hours to fill] for the
                            # production, the projection and the "fills in" of the KPI windows
                            "res": [[res.get("key"), _si(res.get("current")), _si(res.get("capacity")),
                                     res.get("net_hour") or 0, res.get("fill_hours")]
                                    for res in (city.get("resource_projections") or [])],
                        }
                        for city in enriched_cities
                    ],
                })

        account_detail_data = []
        for card in account_cards:
            account_detail_data.append({
                "node_id": str(card["account"].node_id or ""),
                "account_id": str(card["account"].pk),
                "game_account_id": str(card["game_account"].pk),
                "player": card["player_name"],
                "server_id": card["server_id"],
                "server_label": card["server_id"],
                "city_count": card["city_count"],
                "troop_total": card["troop_total"],
                "ship_total": card["ship_total"],
                "resources": card["resources"],
                "free_transporters": card["free_transporters"],
                "max_transporters": card["max_transporters"],
                "free_freighters": card["free_freighters"],
                "max_freighters": card["max_freighters"],
                "total_wine_hours": card["total_wine_hours"],
                "wine_spendings": card["wine_spendings"],
                "troop_columns": card["troop_columns"],
                "fleet_columns": card["fleet_columns"],
                "city_names": card["city_names"],
                "cities": [
                    {
                        "name": str(city.get("name") or "").strip(),
                        "x": _si(city.get("x"), default=0),
                        "y": _si(city.get("y"), default=0),
                        "resource_total": _si(city.get("resource_total")),
                        "cap_pct": _si(city.get("cap_pct")),
                        "wine_hours": city.get("wine_hours"),
                        "troop_total": _si(city.get("troop_total")),
                        "fleet_total": _si(city.get("fleet_total")),
                        "produced_tradegood": _si(city.get("produced_tradegood") or city.get("tradegood")),
                    }
                    for city in card["cities"]
                ],
            })

        # N-101: the history behind the KPI charts is fetched when a modal opens
        # (DashboardHistoryView). Building it costs over a second and most visits never open one.
        history_map = {}

        # N-194: the gold the barbarian farm looted per hour in the last 24 h, beside the account's military upkeep in
        # the income modal (gold only: the resources and the losses are the farm's own screen)
        try:
            from apps.combat.services.farm_value import barbarian_hourly

            barbarians = barbarian_hourly([card["game_account_id"] for card in account_cards])
        except Exception:  # noqa: BLE001 - the dashboard opens without it
            logger.warning("Barbarian profit per hour unavailable", exc_info=True)
            barbarians = {}
        for card in account_cards:
            card["barbarians_per_hour"] = (barbarians.get(card["game_account_id"]) or {}).get("per_hour", 0)
            card["income_with_barbarians"] = int(card.get("income") or 0) + int(card["barbarians_per_hour"] or 0)
        ctx["account_cards"] = account_cards
        ctx["city_options"] = [
            {"name": name, "game_accounts": "|".join(sorted(ids))}
            for name, ids in sorted(city_options.items(), key=lambda item: item[0].lower())
        ]
        ctx["kpi_history"] = history_map
        ctx["resource_modal_data"] = resource_modal_data
        ctx["account_detail_data"] = account_detail_data
        ctx["now_epoch"] = int(timezone.now().timestamp())
        ctx["kpi"] = {
            "gold": total_gold,
            "income": total_income,
            "cities": total_cities,
            "resources": total_resources,
            "troops": total_troops,
            "ships": total_ships,
            "score": total_score,
        }

        # Filter options for dropdowns — evaluate querysets before caching
        nodes = list(Node.objects.filter(active=True).order_by("name"))
        accounts_list = list(accounts)  # already evaluated by the loop above
        ctx["nodes"] = nodes
        ctx["accounts"] = accounts_list

        return {
            "account_cards": account_cards,
            "city_options": ctx["city_options"],
            "kpi_history": history_map,
            "resource_modal_data": resource_modal_data,
            "account_detail_data": account_detail_data,
            "now_epoch": ctx["now_epoch"],
            "kpi": ctx["kpi"],
            "nodes": nodes,
            "accounts": accounts_list,
        }

    def _with_card_prefs(self, ctx):
        """N-274: the user's order and look of the cards (kept per user, applied after the cached panel)."""
        from apps.game.services import card_prefs

        ctx["account_cards"] = card_prefs.apply(ctx.get("account_cards") or [], self.request.user)
        from apps.diplomacy.sharing import decorate_cards
        ctx["account_cards"] = decorate_cards(ctx["account_cards"])
        from apps.accounts.services.login_hold import decorate_cards as decorate_login_holds
        ctx["account_cards"] = decorate_login_holds(ctx["account_cards"])     # N-337
        ctx["card_ui"] = {"themes": card_prefs.themes_for_ui(), "accents": card_prefs.ACCENTS,
                          "mottos": card_prefs.MOTTO_SUGGESTIONS, "motto_max": card_prefs.MOTTO_MAX,
                          "indicators": [{"key": k, "label": label} for k, label in card_prefs.INDICATORS],
                          "gallery": card_prefs.gallery(self.request.user),
                          "advisors": card_prefs.advisors_for_ui(),
                          "urls": {"order": reverse("game:card-order"), "upload": reverse("game:card-image-upload")}}
        return ctx


def character_card(game_account) -> dict | None:
    """N-474: one character's card with the panel's own numbers (the manual control shows the same ones)."""
    accounts = DashboardView.accounts_with(GameAccount.objects.filter(enabled_game_accounts(), pk=game_account.pk))
    return next(iter(DashboardView().build(accounts.filter(pk=game_account.account_id))["account_cards"]), None)


class DashboardHistoryView(LoginRequiredMixin, View):
    """GET /game/history/?period=24h|7d|30d — the series behind the KPI charts (N-101)."""

    CACHE_SECONDS = 300

    def get(self, request, *args, **kwargs):
        period = clean_period(request.GET.get("period"))
        cache_key = f"{get_dashboard_cache_key(request.user.pk, getattr(getattr(request, 'organization', None), 'pk', None))}:history:{period}"
        cached = cache.get(cache_key)
        if cached is not None:
            return JsonResponse({"history": cached, "period": period})

        game_account_ids = list(
            GameAccount.objects.filter(enabled_game_accounts(), snapshot__isnull=False)
            .values_list("pk", flat=True)
        )
        history_map = build_history_map(game_account_ids, period)
        cache.set(cache_key, history_map, self.CACHE_SECONDS)
        return JsonResponse({"history": history_map, "period": period})


def _si(value, default=0) -> int:
    """Safely convert a value to int (handles None, float, string)."""
    if value is None:
        return default
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return default


def _sf(value, default=0.0) -> float:
    """Safely convert a value to float."""
    if value is None:
        return default
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return default


def _named_units(units) -> dict[str, int]:
    """Unit counts by name. A move of troops used to write the unit id ("303": 50) into the snapshot (N-145):
    the id becomes its name and adds to the same unit."""
    from core.catalogs import TRAINING_UNITS

    by_id = {str(u["id"]): u["name"] for group in TRAINING_UNITS.values() for u in group}
    named: dict[str, int] = {}
    for name, count in (units or {}).items() if isinstance(units, dict) else []:
        c = _si(count)
        if c > 0:
            key = by_id.get(str(name).strip(), str(name))
            named[key] = named.get(key, 0) + c
    return named


def _build_military_columns(cities: list[dict], key: str) -> list[str]:
    """Build a stable ordered list of military unit names for table columns."""
    totals: dict[str, int] = {}
    field = "troop_rows" if key == "troop" else "fleet_rows"
    for city in cities:
        for row in city.get(field, []):
            if not isinstance(row, dict):
                continue
            for name, count in (row.get("unit_map") or {}).items():
                totals[name] = totals.get(name, 0) + count
        training = city.get("troop_training" if key == "troop" else "fleet_training") or {}
        for name in training:
            totals[name] = totals.get(name, 0) + _training_quantity(training, name)
        for name, sides in (city.get("troop_moves" if key == "troop" else "fleet_moves") or {}).items():
            totals[name] = totals.get(name, 0) + sum(e["q"] for side in sides.values() for e in side)
    return [
        name for name, _ in sorted(
            totals.items(),
            key=lambda item: (-item[1], item[0]),
        )
    ]


def _build_city_military_rows(city: dict[str, Any], key: str) -> list[dict[str, Any]]:
    own_map_source = city.get("troop_map") if key == "troop" else city.get("fleet_map")
    own_map = dict(own_map_source or {})
    own_total = _si(city.get("troop_total") if key == "troop" else city.get("fleet_total"))
    enemy_forces = city.get("occupation_forces") if key == "troop" else city.get("blockade_forces")
    enemy_label = "Ocupantes" if key == "troop" else "Bloqueio"

    training = city.get("troop_training") if key == "troop" else city.get("fleet_training")
    rows: list[dict[str, Any]] = []
    moving = city.get("troop_moves") if key == "troop" else city.get("fleet_moves")
    if own_total > 0 or training or moving or not enemy_forces:
        rows.append({
            "kind": "own",
            "label": "Próprias",
            "owner_name": "",
            "unit_map": own_map,
            "total": own_total,
        })

    for force in enemy_forces or []:
        if not isinstance(force, dict):
            continue
        unit_map = {
            str(name): _si(count)
            for name, count in (force.get("units") or {}).items()
            if _si(count) > 0
        }
        total = _si(force.get("total"))
        if total <= 0 and not unit_map:
            continue
        rows.append({
            "kind": "enemy",
            "label": enemy_label,
            "owner_name": str(force.get("player") or "").strip(),
            "unit_map": unit_map,
            "total": total if total > 0 else sum(unit_map.values()),
        })

    return rows


def _training_by_city(base: dict, key: str, now: int | None = None) -> dict[int, dict[str, list[dict[str, Any]]]]:
    """N-329: each order in the barracks/shipyard queue per city, as the training job last read it.

    city id -> unit name -> [{"quantity", "ends_at", "eta"}], one item per order, soonest first. An order already
    ended is left out (its units are in the garrison now). The page counts "eta" down from "ends_at".
    """
    import time

    now = int(now if now is not None else time.time())
    raw = ((base or {}).get(key) or {}).get("cities") if isinstance((base or {}).get(key), dict) else None
    out: dict[int, dict[str, list[dict[str, Any]]]] = {}
    for cid, entries in (raw.items() if isinstance(raw, dict) else []):
        city_id = _si(cid, default=None)
        if city_id is None:
            continue
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            ends_at = _si(entry.get("ends_at"))
            quantity = _si(entry.get("quantity"))
            label = str(entry.get("unit") or entry.get("unit_id") or "").strip()
            if ends_at <= now or quantity <= 0 or not label:
                continue
            name = next(iter(_named_units({label: 1})), label)
            out.setdefault(city_id, {}).setdefault(name, []).append(
                {"quantity": quantity, "ends_at": ends_at, "eta": _short_eta(ends_at - now)})
    for units in out.values():
        for orders in units.values():
            orders.sort(key=lambda o: o["ends_at"])
    return out


def _training_quantity(training: dict[str, list[dict[str, Any]]], name: str | None = None) -> int:
    return sum(o["quantity"] for unit, orders in (training or {}).items() if name is None or unit == name for o in orders)


def _short_eta(seconds: int) -> str:
    """4h08, 20m, 1d02h; under a minute is 1m. The page's countdown writes it the same way."""
    minutes = max(1, (int(seconds) + 59) // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes:02d}"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours:02d}h"


# movement names that differ from the military view's (N-329)
_MOVE_ALIASES = {"Navio Aríete": "Trireme", "Navio Tender": "Reparador"}
_CARGO_SHIPS = {"Barco mercante", "Cargueiro"}


def _military_moves(moves: dict, own_ids: set[str]) -> tuple[dict, dict, list[dict[str, Any]]]:
    """N-329: one's own troops and warships on their way, from the movements reading.

    -> (troops, fleet, away): troops/fleet are city id -> unit -> {"in": [...], "out": [...]}, each item
    {"q", "e" (arrival, 0 while the ships still load), "p" (the other city), "l" (the mission)}. Units leaving are no
    longer in the city's garrison, so "out" says where they went; "away" holds the cities of others they go to.
    """
    troops: dict[str, dict] = {}
    fleet: dict[str, dict] = {}
    away: dict[str, dict[str, Any]] = {}

    def place(p: dict, foreign: bool) -> str:
        name = str(p.get("name") or "?")
        return f"{name} ({p['player']})" if foreign and p.get("player") else name

    for row in (moves or {}).get("military") or []:
        returning = bool(row.get("returning"))
        origin, target = row.get("origin") or {}, row.get("target") or {}
        dest, src = (origin, target) if returning else (target, origin)
        dest_id, src_id = str(dest.get("city_id") or ""), str(src.get("city_id") or "")
        units = [("troop", troops, str(t.get("name") or ""), _si(t.get("amount"))) for t in row.get("troops") or []]
        units += [("fleet", fleet, _MOVE_ALIASES.get(str(s.get("name") or ""), str(s.get("name") or "")), _si(s.get("amount")))
                  for s in row.get("ships") or [] if str(s.get("name") or "") not in _CARGO_SHIPS]
        for kind, bucket, name, quantity in units:
            if not name or quantity <= 0:
                continue
            item = {"q": quantity, "e": _si(row.get("arrives_at")), "l": str(row.get("label") or "")}
            if dest_id in own_ids:
                bucket.setdefault(dest_id, {}).setdefault(name, {"in": [], "out": []})["in"].append(
                    {**item, "p": place(src, src_id not in own_ids)})
            elif not returning and dest_id:
                city = away.setdefault(dest_id, {"id": dest_id, "name": str(dest.get("name") or "?"),
                                                 "player": str(dest.get("player") or ""), "troop_moves": {}, "fleet_moves": {}})
                city[f"{kind}_moves"].setdefault(name, {"in": [], "out": []})["in"].append(
                    {**item, "p": place(src, src_id not in own_ids)})
            if src_id in own_ids and not returning:
                bucket.setdefault(src_id, {}).setdefault(name, {"in": [], "out": []})["out"].append(
                    {**item, "p": place(dest, dest_id not in own_ids)})
    for bucket in (troops, fleet, *[{"_": c["troop_moves"], "__": c["fleet_moves"]} for c in away.values()]):
        for units in bucket.values():
            for sides in units.values():
                for side in sides.values():
                    side.sort(key=lambda e: e["e"] or 0)
    return troops, fleet, sorted(away.values(), key=lambda c: (c["player"], c["name"]))


def _cell(count: int, name: str, training: list | None, moving: dict | None) -> dict[str, Any]:
    """One table cell: the garrison count and, for the hover card, what trains and what moves with this unit.
    The marks under the count are worked out here and again on the page, which drops what has ended."""
    import json
    import time

    now = int(time.time())
    train = [{"q": o["quantity"], "e": o["ends_at"], "o": i} for i, o in enumerate(training or [], start=1)]
    came = list((moving or {}).get("in") or [])
    went = list((moving or {}).get("out") or [])
    tip = {"unit": name, "train": train, "in": came, "out": went} if (train or came or went) else None
    return {
        "count": count,
        "tip": tip,
        "tip_json": json.dumps(tip, ensure_ascii=False) if tip else "",
        "train": sum(o["q"] for o in train if o["e"] > now),
        "in": sum(e["q"] for e in came if not e["e"] or e["e"] > now),
        "out": sum(e["q"] for e in went if not e["e"] or e["e"] > now),
    }


def _military_cells(row: dict[str, Any], training: dict, moving: dict, columns: list[str]) -> list[dict[str, Any]]:
    """One cell per unit column; on one's own row, what trains and moves with that unit."""
    own = row.get("kind") == "own"
    return [
        _cell(row["unit_map"].get(name, 0), name, (training or {}).get(name) if own else None,
              (moving or {}).get(name) if own else None)
        for name in columns
    ]


def _away_row(city: dict[str, Any], key: str, columns: list[str]) -> dict[str, Any]:
    """A city of someone else that one's own units are going to (N-329): only what is on its way there."""
    moving = city["troop_moves"] if key == "troop" else city["fleet_moves"]
    cells = [_cell(0, name, None, moving.get(name)) for name in columns]
    return {"name": city["name"], "player": city["player"], "cells": cells, "total": sum(c["in"] for c in cells)}


def _duration_human(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours < 24:
        return f"{hours}h {minutes}m"
    days = hours // 24
    return f"{days}d {hours % 24}h"


def _quick_build_options(city: dict[str, Any]) -> dict[str, Any]:
    """N-144: what the "+" of a city offers: its buildings to raise and the new ones it can build (with their pictures)."""
    from django.templatetags.static import static

    from core.catalogs import get_building_info

    def icon(building: str) -> str:
        name = get_building_info(building).get("icon")
        return static(f"game/buildings/{name}") if name else ""

    upgrades = []
    for item in city.get("buildings") or []:
        if not isinstance(item, dict):
            continue
        building = str(item.get("building") or "")
        if not building or building == "empty" or item.get("position") is None:
            continue
        upgrades.append({
            "position": str(item.get("position")),
            "building": building,
            "name": str(get_building_info(building).get("name") or building),
            "icon": icon(building),
            "level": _si(item.get("level")),
            "upgrading": bool(item.get("is_upgrading")),
        })
    upgrades.sort(key=lambda b: b["name"])
    new = []
    for option in city.get("available_build_options") or []:
        if not isinstance(option, dict) or not option.get("researched", True) or not option.get("available_positions"):
            continue
        building = str(option.get("building") or "")
        new.append({
            "building": building,
            "name": str(option.get("name") or get_building_info(building).get("name") or building),
            "icon": icon(building),
            "slot_types": list(option.get("slot_types") or []),
            "preferred_position": str(option.get("preferred_position") or ""),
        })
    return {"id": str(city.get("id") or ""), "name": str(city.get("name") or ""), "upgrades": upgrades, "new": new}


def _annotate_building_remaining(city: dict[str, Any]) -> dict[str, Any]:
    now_ts = int(timezone.now().timestamp())
    buildings = city.get("buildings") or []
    if not isinstance(buildings, list):
        return city

    out: list[dict[str, Any]] = []
    for item in buildings:
        if not isinstance(item, dict):
            out.append(item)
            continue
        current = dict(item)
        end_at = _si(current.get("construction_end_at"), 0)
        if bool(current.get("is_upgrading")) and end_at > now_ts:
            remaining = max(0, end_at - now_ts)
            current["construction_remaining_seconds"] = remaining
            current["construction_remaining_human"] = _duration_human(remaining)
        out.append(current)

    city = dict(city)
    city["buildings"] = out
    return city


# Ikariam numbering: tradegood IDs and storage keys use the SAME mapping:
#   0/"resource"=wood, 1/"1"=wine, 2/"2"=marble, 3/"3"=crystal, 4/"4"=sulfur
RESOURCE_PROJECTION_META = {
    "wood": {"label": "Madeira", "icon": "game/resources/icon_wood.png", "tradegood": 0, "res_key": "resource"},
    "wine": {"label": "Vinho", "icon": "game/resources/icon_wine.png", "tradegood": 1, "res_key": "1"},
    "marble": {"label": "Mármore", "icon": "game/resources/icon_marble.png", "tradegood": 2, "res_key": "2"},
    "crystal": {"label": "Cristal", "icon": "game/resources/icon_glass.png", "tradegood": 3, "res_key": "3"},
    "sulfur": {"label": "Enxofre", "icon": "game/resources/icon_sulfur.png", "tradegood": 4, "res_key": "4"},
}


def _build_city_resource_projections(
    cities: list[dict],
    wood_production_per_hour: float,
    tradegood_production_per_hour: float,
    global_wine_spendings: float = 0,
    snapshot_updated_at=None,
) -> dict[int, dict]:
    """Estimate current fill pressure and fill time per resource and city."""
    if not cities:
        return {}

    snapshot_epoch = None
    if snapshot_updated_at is not None:
        if isinstance(snapshot_updated_at, datetime):
            snapshot_epoch = int(snapshot_updated_at.timestamp())
        else:
            try:
                snapshot_epoch = int(snapshot_updated_at.timestamp())
            except AttributeError:
                snapshot_epoch = None

    # Pre-compute population-weighted wine distribution for fallback.
    # Ikariam doesn't expose per-city wine consumption in the city HTML,
    # so we distribute global_wine_spendings proportionally by population.
    total_pop = sum(_si(c.get("population")) for c in cities)
    city_wine_fallback: dict[int, float] = {}
    if global_wine_spendings > 0:
        for c in cities:
            cid = _si(c.get("id"), default=-1)
            pop = _si(c.get("population"))
            if total_pop > 0:
                city_wine_fallback[cid] = global_wine_spendings * (pop / total_pop)
            else:
                city_wine_fallback[cid] = global_wine_spendings / max(len(cities), 1)

    projections: dict[int, dict] = {}
    for city in cities:
        capacity = _si(city.get("warehouse_capacity"))
        max_resources = city.get("max_resources") if isinstance(city.get("max_resources"), dict) else {}
        market_resources = city.get("market_resources") if isinstance(city.get("market_resources"), dict) else {}
        tradegood = _si(city.get("produced_tradegood") or city.get("tradegood"), default=-1)
        city_id = _si(city.get("id"), default=-1)
        # Respect the city snapshot value as the source of truth. Zero is valid
        # for cities with tavern wine turned off, so do not redistribute account totals here.
        wine_consumption = float(_si(city.get("wine_consumption")))
        # Per-city rates: only use city-specific data (no guessing with averages)
        wood_rate = float(city.get("resource_production_per_hour") or 0)
        luxury_rate = float(city.get("tradegood_production_per_hour") or 0)
        city_resources = []

        for key in ("wood", "wine", "marble", "crystal", "sulfur"):
            meta = RESOURCE_PROJECTION_META[key]
            current = _si(city.get(key))
            res_key = meta["res_key"]
            resource_capacity = _si(max_resources.get(res_key), default=capacity)
            pct = round(current / resource_capacity * 100) if resource_capacity > 0 else 0
            market = _si(market_resources.get(res_key))

            production_hour = 0.0
            consumption_hour = 0.0
            if key == "wood":
                production_hour = wood_rate
            elif key == "wine":
                production_hour = luxury_rate if tradegood == 1 else 0.0
                consumption_hour = wine_consumption
            elif tradegood == meta["tradegood"]:
                production_hour = luxury_rate

            net_hour = production_hour - consumption_hour

            if current >= resource_capacity > 0:
                fill_hours = 0.0
            elif net_hour > 0 and resource_capacity > current:
                fill_hours = round((resource_capacity - current) / net_hour, 1)
            else:
                fill_hours = None

            city_resources.append({
                "key": key,
                "label": meta["label"],
                "icon": meta["icon"],
                "current": current,
                "base_current": current,
                "projected_current": current,
                "capacity": resource_capacity,
                "pct": pct,
                "market": market,
                "production_hour": round(production_hour, 1),
                "consumption_hour": round(consumption_hour, 1),
                "net_hour": round(net_hour, 1),
                "fill_hours": fill_hours,
                "will_fill": fill_hours is not None,
                "snapshot_epoch": snapshot_epoch,
            })

        cap_resource = max(city_resources, key=lambda item: (item["pct"], item["current"])) if city_resources else None
        projections[city_id] = {
            "resources": city_resources,
            "cap_resource": cap_resource,
            "cap_pct": cap_resource["pct"] if cap_resource else 0,
            "fill_hours": cap_resource["fill_hours"] if cap_resource else None,
        }

    return projections
