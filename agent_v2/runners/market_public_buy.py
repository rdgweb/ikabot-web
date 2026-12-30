"""Runner Compra no Mercado Geral (ac=812, N-350, N-354).

Created by the hub when a construction plan of an account open to the general market lacks a resource. Each run:

1. reads the order from the hub -- it grows when another city of the same Branch Office joins it, and stops buying
   when it is no longer open;
2. follows every trip at sea (the ships take the gold to the seller and come back loaded, "Trocar(Comprar)" in the
   military advisor; the trade advisor confirms the arrival); a trip that arrives is sent on to the cities it was for;
3. buys what is still missing from as many sellers as the free merchant ships and the gold allow.

Rules: never from a city or player registered in the hub (the hub filters the offers); cheapest first, never above
the account's price per unit, the price checked again when buying; the gold kept is the account's reserve (Res. Ouro),
read live from the game; the offers read go to the general market page (only the resource read is replaced there).

Inputs (from the hub): public_order_id, resource_idx, target_city_id/name, buyer_city_id/name,
buyer_branchoffice_pos, amount_total, amount_needed; carried between runs: trips (the ones at sea), stop (why buying
ended while trips were still at sea).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from core.runner_registry import register_runner
from services.action_points import wait_for_point
from runners.base import RunnerResult
from runners.market import RESOURCE_INPUT_KEYS, RESOURCE_LABELS, InternalMarketBuyRunner
from sessions.game_session_service import LoginCooldownActive

logger = logging.getLogger(__name__)

MAX_PAGES = 2
SHIPS_RETRY_SECONDS = 10 * 60
# N-365: the buying city has no action point left (each purchase takes one until the ships come back). Nothing was
# bought, so the same purchase waits like the internal market does (N-245): 10m, 20m, 40m, then 1h, ~10h in all.
ACTION_POINTS_FEEDBACK = ("pontos de a", "action point", "aktionspunkt", "puntos de acci")
ACTION_POINTS_MAX_RETRIES = 12
ACTION_POINTS_MAX_WAIT_SECONDS = 3600
OFFER_GONE_RETRIES = 5
MAX_SELLERS_PER_RUN = 5
_LEGACY_TRIP_KEYS = ("purchase_monitor_mode", "trip_purchase_id", "trip_amount", "trip_seller_city_id",
                     "purchase_started_at", "purchase_expected_outbound_seconds", "purchase_expected_total_seconds",
                     "purchase_baseline_amount", "delivered")


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fmt(value: int) -> str:
    return f"{int(value):,}".replace(",", ".")


def live_gold(client) -> int | None:
    """The account's gold now, from the game's header (None = could not read)."""
    try:
        resp = client._request(
            "GET", client._server_url, params={"view": "updateGlobalData", "ajax": "1"},
            headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest", "Referer": client._server_url},
        )
        for cmd in resp.json():
            if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "updateGlobalData" and isinstance(cmd[1], dict):
                header = cmd[1].get("headerData")
                if isinstance(header, dict) and header.get("gold") is not None:
                    return int(float(str(header.get("gold")).replace(",", "")))
    except Exception as exc:
        logger.debug("Failed to read live gold: %s", exc)
    return None


def rank_offers(offers: list[dict], allowed: set[int], max_price: int) -> list[dict]:
    """Offers of cities the account may buy from, within the price per unit: cheapest first, then the nearest."""
    fits = [o for o in offers
            if _to_int(o.get("city_id")) in allowed and _to_int(o.get("unit_price")) > 0 and _to_int(o.get("amount")) > 0
            and (not max_price or _to_int(o.get("unit_price")) <= max_price)]
    return sorted(fits, key=lambda o: (_to_int(o.get("unit_price")), _to_int(o.get("distance"))))


_CARGO_CLASSES = {0: {"wood"}, 1: {"wine"}, 2: {"marble"}, 3: {"glass", "crystal"}, 4: {"sulfur"}}


def _is_trade(movement: dict) -> bool:
    text = str((movement.get("event") or {}).get("missionText") or "")
    return "Trocar" in text or "Comprar" in text or "trade" in text.lower()


def _cargo_of(movement: dict, resource_idx: int) -> int | None:
    """How much of the resource the movement carries; None when the game sent no cargo list."""
    items = movement.get("resources")
    if not isinstance(items, list):
        return None
    names = _CARGO_CLASSES.get(int(resource_idx), set())
    total = 0
    for item in items:
        if isinstance(item, dict) and set(str(item.get("cssClass") or "").split()) & names:
            total += _to_int(str(item.get("amount") or "0").replace(".", "").replace(",", ""))
    return total


def empty_returns(movements: list[dict], seller_city_id: int, resource_idx: int) -> int:
    """N-360: own trade ships coming back from the seller without the resource -- the seller did not deliver (the game
    gives the gold back when the ships get there). Counted only when every ship coming back from that seller is empty;
    a mix (one lot loaded, one not) is left to the usual arrival check."""
    empty = loaded = 0
    for m in movements or []:
        if not isinstance(m, dict) or not m.get("isOwnArmyOrFleet") or not _is_trade(m):
            continue
        event = m.get("event") or {}
        if not (bool(event.get("isFleetReturning")) or _to_int(event.get("isReturning")) == 1):
            continue
        cities = {str((m.get(k) or {}).get("cityId") or "") for k in ("origin", "source", "target")}
        if str(seller_city_id) not in cities:
            continue
        cargo = _cargo_of(m, resource_idx)
        if cargo is None:
            return 0
        if cargo > 0:
            loaded += 1
        else:
            empty += 1
    return 0 if loaded else empty


def without_taken(offers: list[dict], taken: dict) -> list[dict]:
    """N-360: the listing still shows what we bought and the ships did not load yet -- only the rest is for sale."""
    out = []
    for offer in offers:
        left = _to_int(offer.get("amount")) - _to_int((taken or {}).get(str(_to_int(offer.get("city_id")))))
        if left > 0:
            out.append({**offer, "amount": left})
    return out


def pick_offer(offers: list[dict], allowed: set[int], max_price: int) -> dict | None:
    ranked = rank_offers(offers, allowed, max_price)
    return ranked[0] if ranked else None


def split_to_targets(amount: int, buyer_city_id: int, targets: list[dict]) -> dict[int, int]:
    """What of a trip that arrived in the buyer city goes on to each other city: what it still lacks, in the order the
    cities asked; the rest stays in the buyer city."""
    left, out = int(amount), {}
    for t in targets:
        city_id = _to_int(t.get("city_id"))
        if city_id <= 0 or city_id == buyer_city_id or left <= 0:
            continue
        give = min(left, max(0, _to_int(t.get("need")) - _to_int(t.get("sent"))))
        if give > 0:
            out[city_id] = give
            left -= give
    return out


def _legacy_trips(inputs: dict) -> list[dict]:
    """A trip followed by an agent before 0.6.19 (one at a time) becomes the list."""
    if inputs.get("purchase_monitor_mode") != "await_arrival":
        return []
    return [{
        "purchase_id": str(inputs.get("trip_purchase_id") or ""), "amount": _to_int(inputs.get("trip_amount")),
        "seller_city_id": _to_int(inputs.get("trip_seller_city_id")), "seller": "",
        "started_at": _to_int(inputs.get("purchase_started_at")),
        "outbound": _to_int(inputs.get("purchase_expected_outbound_seconds")),
        "total": _to_int(inputs.get("purchase_expected_total_seconds")),
        "baseline": _to_int(inputs.get("purchase_baseline_amount")),
    }]


@register_runner(812)
class PublicMarketBuyRunner(InternalMarketBuyRunner):
    _PURCHASE_LABEL = "Compra no mercado geral"

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid, aid, ga_id = job["job_id"], job["account_id"], job.get("game_account_id")
        self._ga_id = str(ga_id or "")   # N-378: forwarding the goods leaves the raids' ships alone
        inputs = dict(job.get("inputs") or {})
        order_id = str(inputs.get("public_order_id") or "")
        resource_idx = _to_int(inputs.get("resource_idx"))
        buyer_city_id = _to_int(inputs.get("buyer_city_id"))
        bo_pos = _to_int(inputs.get("buyer_branchoffice_pos"), -1)
        label = RESOURCE_LABELS.get(resource_idx, str(resource_idx)).lower()
        buyer_name = str(inputs.get("buyer_city_name") or buyer_city_id)
        if not order_id or buyer_city_id <= 0 or bo_pos < 0 or _to_int(inputs.get("amount_total")) <= 0:
            self.log(jid, "error", "Compra no mercado geral sem os dados da ordem")
            return RunnerResult(success=False, data={"error": "missing_inputs"})

        trips = [dict(t) for t in (inputs.get("trips") or []) if isinstance(t, dict)] or _legacy_trips(inputs)
        inputs = {k: v for k, v in inputs.items() if k not in _LEGACY_TRIP_KEYS}
        state = self._order_state(order_id, inputs)
        total, open_ = state["amount_target"], state["status"] == "open"
        targets = state["targets"]

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        session_key = ga_id or aid
        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)

            # 1. the trips at sea
            pending, delays = [], []
            failed = str(inputs.get("stop_failed") or "")
            refunded = self._refunded_trips(jid, client, trips, buyer_city_id, resource_idx) if trips else set()
            for trip in trips:
                if id(trip) in refunded:
                    seller = trip.get("seller") or trip.get("seller_city_id")
                    self._report_trip(order_id, str(trip.get("purchase_id") or ""), {"status": "refunded"})
                    self.log(jid, "warn", f"Mercado geral: {seller} nao entregou {_fmt(_to_int(trip.get('amount')))} de {label}"
                             " -- os barcos voltam vazios e o ouro foi devolvido; compra segue com outro vendedor")
                    continue
                status = self._check_purchase_arrival_status(
                    jid=jid, client=client, buyer_city_id=buyer_city_id, seller_city_id=_to_int(trip.get("seller_city_id")),
                    resource_idx=resource_idx, amount=_to_int(trip.get("amount")), baseline_amount=_to_int(trip.get("baseline")),
                    purchase_started_at=_to_int(trip.get("started_at")), expected_outbound_seconds=_to_int(trip.get("outbound")),
                    expected_total_seconds=_to_int(trip.get("total")),
                )
                if status["state"] == "pending":
                    pending.append(trip)
                    delays.append(int(status["delay_seconds"]))
                elif status["state"] == "arrived":
                    targets = self._arrived(jid, client, order_id, trip, buyer_city_id, buyer_name, resource_idx, label,
                                            targets)
                else:
                    failed = f"viagem de {trip.get('seller') or trip.get('seller_city_id')} nao confirmada"
                    self._report_trip(order_id, str(trip.get("purchase_id") or ""),
                                      {"status": "failed", "note": f"{failed}: {status.get('error') or status.get('mode')}"})
                    self.log(jid, "error", f"Mercado geral: {failed}")
            state = self._order_state(order_id, {**inputs, "amount_total": total})
            bought, delivered = state["amount_bought"], state["amount_delivered"]
            total = max(total, state["amount_target"])

            # 2. buy what is still missing
            stop = str(inputs.get("stop") or "")
            stop_status = str(inputs.get("stop_status") or "stopped")
            wait = None
            points = _to_int(inputs.get("action_points_retry_count"))
            resting = _to_int(inputs.get("action_points_until")) - int(time.time())   # trips checked meanwhile don't buy
            if open_ and not failed and not stop and bought < total and resting > 0:
                wait = resting
            elif open_ and not failed and not stop and bought < total:
                outcome = self._buy_round(jid, job, client, order_id=order_id, resource_idx=resource_idx,
                                          buyer_city_id=buyer_city_id, bo_pos=bo_pos, missing=total - bought,
                                          label=label, buyer_name=buyer_name, purpose=state.get("purpose", ""))
                pending.extend(outcome["trips"])
                delays.extend(outcome["delays"])
                bought += sum(_to_int(t.get("amount")) for t in outcome["trips"])
                stop, stop_status, wait = outcome["stop"], outcome["stop_status"], outcome["wait"]
                points = outcome.get("action_points", 0)
            self.save_game_client(session_key, client)

            # 3. what is left: follow the trips, wait for ships, or end
            if pending or (wait and not failed and not stop and open_):
                next_inputs = {**inputs, "trips": pending, "stop": stop, "stop_status": stop_status,
                               "stop_failed": failed, "amount_total": total, "action_points_retry_count": points,
                               "action_points_until": int(time.time()) + wait if points and wait else
                               _to_int(inputs.get("action_points_until"))}
                delay = min(delays + ([wait] if wait else []))
                return RunnerResult(success=True, reschedule_seconds=max(self._POLL_MIN_SECONDS, delay),
                                    reschedule_inputs=next_inputs,
                                    data={"status": "trips_at_sea" if pending else "waiting_ships", "trips": len(pending)})
            if failed:
                self._finish(order_id, "failed", failed)
                return RunnerResult(success=False, data={"error": failed})
            if delivered >= total:
                self._finish(order_id, "done", f"{_fmt(delivered)} de {label} comprados")
                self.log(jid, "info", f"Mercado geral: compra concluida -- {_fmt(delivered)} de {label} em {buyer_name}")
                return RunnerResult(success=True, data={"status": "done", "delivered": delivered})
            if stop:
                self._finish(order_id, stop_status, stop)
                self.log(jid, "info", f"Mercado geral: compra parada -- {stop}")
                return RunnerResult(success=True, data={"status": stop_status, "reason": stop})
            if open_ and bought >= total:      # everything bought, part of it lost at sea
                self._finish(order_id, "done", f"{_fmt(delivered)} de {_fmt(total)} de {label} entregues")
                return RunnerResult(success=True, data={"status": "done", "delivered": delivered})
            # the order is no longer open (cancelled on the hub) and nothing is at sea
            return RunnerResult(success=True, data={"status": state["status"]})
        except LoginCooldownActive:
            raise
        except Exception as exc:
            self.log(jid, "error", f"Mercado geral: compra falhou ({exc})")
            if not trips:
                self._finish(order_id, "failed", str(exc)[:200])
                return RunnerResult(success=False, data={"error": str(exc)})
            # trips still at sea: follow them in the next run instead of losing them
            return RunnerResult(success=True, reschedule_seconds=self._POLL_MIN_SECONDS * 5,
                                reschedule_inputs={**inputs, "trips": trips}, data={"status": "retry", "error": str(exc)})

    # ---- the order on the hub -----------------------------------------------------------------------------------
    def _order_state(self, order_id: str, inputs: dict) -> dict:
        fallback = {"status": "open", "amount_target": _to_int(inputs.get("amount_total")), "amount_bought": 0,
                    "amount_delivered": 0, "targets": [{"city_id": _to_int(inputs.get("target_city_id")),
                                                        "city_name": inputs.get("target_city_name") or "",
                                                        "need": _to_int(inputs.get("amount_total")), "sent": 0}]}
        try:
            state = self.hub.get_public_market_order(order_id) or {}
        except Exception as exc:       # an older hub or a hiccup: what the job was created with
            logger.debug("Order %s not read: %s", order_id, exc)
            return fallback
        return {**fallback, **{k: v for k, v in state.items() if v is not None},
                "amount_target": max(_to_int(state.get("amount_target")), 0) or fallback["amount_target"]}

    # ---- a trip that arrived ------------------------------------------------------------------------------------
    def _arrived(self, jid, client, order_id, trip, buyer_city_id, buyer_name, resource_idx, label, targets) -> list[dict]:
        amount = _to_int(trip.get("amount"))
        plan = split_to_targets(amount, buyer_city_id, targets)
        sent = {}
        names = {_to_int(t.get("city_id")): str(t.get("city_name") or t.get("city_id")) for t in targets}
        for city_id, qty in plan.items():
            done = self._forward(jid, client, buyer_city_id, city_id, resource_idx, qty, buyer_name, names.get(city_id, ""))
            if done:
                sent[str(city_id)] = done
        self._report_trip(order_id, str(trip.get("purchase_id") or ""),
                          {"status": "delivered", "forwarded": bool(sent), "forwarded_to": sent})
        where = ", ".join(f"{_fmt(q)} para {names.get(int(c), c)}" for c, q in sent.items())
        self.log(jid, "info", f"Mercado geral: {_fmt(amount)} de {label} chegaram em {buyer_name}"
                 + (f"; seguem {where}" if where else ""))
        for t in targets:
            t["sent"] = _to_int(t.get("sent")) + _to_int(sent.get(str(t.get("city_id"))))
        return targets

    def _forward(self, jid, client, buyer_city_id, target_city_id, resource_idx, amount, buyer_name, target_name) -> int:
        """Send part of a trip on to a city of the order; returns what left."""
        if target_city_id <= 0 or target_city_id == buyer_city_id or amount <= 0:
            return 0
        from services.resource_transport import prepare_transport, submit_transport

        key = RESOURCE_INPUT_KEYS.get(resource_idx, "wood")
        try:
            plan = prepare_transport(client, from_city_id=buyer_city_id, to_city_id=target_city_id, requested={key: amount},
                                     held_ships=self.ships_held(jid, getattr(self, "_ga_id", "")))
            result = submit_transport(client, plan)
        except Exception as exc:
            self.log(jid, "warn", f"Mercado geral: envio de {buyer_name} para {target_name} nao feito ({exc}); o plano leva depois")
            return 0
        sent = _to_int(getattr(plan, "total_dispatched", 0))
        if not (isinstance(result, dict) and result.get("ok", True)) or sent <= 0:
            self.log(jid, "warn", f"Mercado geral: envio de {buyer_name} para {target_name} nao saiu; o plano leva depois")
            return 0
        return min(sent, amount)

    # ---- buying -------------------------------------------------------------------------------------------------
    def _buy_round(self, jid, job, client, *, order_id, resource_idx, buyer_city_id, bo_pos, missing, label,
                   buyer_name, purpose) -> dict:
        """Buys up to `missing` from the cheapest allowed sellers, one after the other, while ships and gold last.
        Returns {trips, delays, stop, stop_status, wait}."""
        from game_client.actions.market import BuyAction
        from game_client.actions.market_scan import OFFER_TYPE_SELL, MarketScanAction
        from services.resource_transport import estimate_next_ship_availability, fetch_city_state

        out = {"trips": [], "delays": [], "stop": "", "stop_status": "stopped", "wait": None, "action_points": 0}
        ga_id = str(job.get("game_account_id") or "")
        terms = self.hub.get_public_market_terms(ga_id) or {}
        if not terms.get("open"):
            out.update(stop="conta fechada para o mercado geral", stop_status="cancelled")
            return out
        max_price, min_gold = _to_int(terms.get("max_price")), _to_int(terms.get("min_gold"))
        gold = live_gold(client)
        if gold is None:
            out.update(stop="ouro da conta nao lido")
            return out
        left = gold - min_gold
        if left <= 0:
            out.update(stop=f"ouro ({_fmt(gold)}) na reserva de {_fmt(min_gold)}")
            return out

        listing = MarketScanAction(client).search(buyer_city_id, bo_pos, resource_idx, offer_type=OFFER_TYPE_SELL,
                                                  max_pages=MAX_PAGES)
        offers = list(listing.get("offers") or [])
        try:     # the general market page sees what was read (only this resource is replaced there)
            self.hub.save_public_market_scan(game_account_id=ga_id, job_id=jid, scans=[{
                "city_id": buyer_city_id, "city_name": buyer_name, "kind": "full", "bo_level": 0,
                "max_range": _to_int(listing.get("max_range")), "range_before": _to_int(listing.get("max_range")),
                "offers": offers, "resources": [resource_idx],
            }])
        except Exception as exc:
            self.log(jid, "warn", f"Mercado geral: pagina do mercado nao atualizada ({exc})")
        limits = self.hub.public_offer_limits(game_account_id=ga_id, offers=offers, resource_idx=resource_idx) if offers else {}
        allowed = set(limits.get("allowed_city_ids") or [])
        ranked = rank_offers(without_taken(offers, limits.get("taken") or {}), allowed, max_price)
        if not ranked:
            out["stop"] = (f"sem oferta de {label} ate {max_price} de ouro por unidade" if max_price
                           else f"sem oferta de {label} ao alcance")
            return out

        key = RESOURCE_INPUT_KEYS.get(resource_idx, "wood")
        retries = 0
        # N-377: a seller another character sharing IP with this one is trading with now -> the game refuses
        verdicts = self.hub.interaction_check(ga_id, city_ids=[str(_to_int(o.get("city_id"))) for o in ranked[:MAX_SELLERS_PER_RUN * 3]])
        held = {c for c, v in (verdicts or {}).items() if not v.get("ok", True)}
        if held:
            self.log(jid, "info", f"Mercado geral: {len(held)} vendedor(es) com outra conta da partilha de IP agora; ficam para depois")
            ranked = [o for o in ranked if str(_to_int(o.get("city_id"))) not in held]
        for offer in ranked[:MAX_SELLERS_PER_RUN]:
            if missing <= 0:
                break
            price, seller_id = _to_int(offer.get("unit_price")), _to_int(offer.get("city_id"))
            qty = min(missing, _to_int(offer.get("amount")), left // price)
            if qty <= 0:
                if not out["trips"]:
                    out["stop"] = f"reserva de ouro de {_fmt(min_gold)}"
                break
            preview = self._preview_purchase_eta(client, buyer_city_id=buyer_city_id, buyer_branchoffice_pos=bo_pos,
                                                 seller_city_id=seller_id, resource_idx=resource_idx, amount=qty)
            fits = self._available_purchase_amount(amount=qty, preview=preview)
            if fits <= 0:       # every merchant ship is out: the next purchase waits for them to come back
                ships_wait = _to_int((estimate_next_ship_availability(client, use_freighters=False) or {}).get("wait_seconds"))
                out["wait"] = max(self._POLL_MIN_SECONDS, min(ships_wait or SHIPS_RETRY_SECONDS, self._POLL_MAX_SECONDS))
                self.log(jid, "info", f"Mercado geral: sem barcos mercantes livres em {buyer_name}; "
                         f"falta comprar {_fmt(missing)} de {label}")
                break
            if fits < qty:
                preview = self._preview_purchase_eta(client, buyer_city_id=buyer_city_id, buyer_branchoffice_pos=bo_pos,
                                                     seller_city_id=seller_id, resource_idx=resource_idx, amount=fits)
            baseline = int(fetch_city_state(client, buyer_city_id).available_resources.get(key, 0))
            action = BuyAction(client)
            try:
                action.execute(buyer_city_id=buyer_city_id, buyer_branchoffice_pos=bo_pos, seller_city_id=seller_id,
                               seller_branchoffice_pos=0, resource_idx=resource_idx, amount=fits, max_unit_price=price,
                               cap_to_available=True, cap_to_ships=True)
            except LoginCooldownActive:
                raise
            except Exception as exc:
                text = str(exc).lower()
                if "transporters" in text:
                    out["wait"] = SHIPS_RETRY_SECONDS
                    break
                if any(key in text for key in ACTION_POINTS_FEEDBACK):
                    tries = _to_int((job.get("inputs") or {}).get("action_points_retry_count")) + 1
                    if tries > ACTION_POINTS_MAX_RETRIES:
                        out.update(stop=f"{buyer_name} sem pontos de ação há horas", stop_status="failed")
                        break
                    out["wait"] = wait_for_point(self.hub, self._ga_id, buyer_city_id,
                                                 min(ACTION_POINTS_MAX_WAIT_SECONDS, 600 * 2 ** (tries - 1)))
                    out["action_points"] = tries
                    self.log(jid, "warn", f"Mercado geral: {buyer_name} sem pontos de ação; nada foi comprado agora. "
                             f"Nova tentativa em {out['wait'] // 60} min ({tries}/{ACTION_POINTS_MAX_RETRIES})")
                    break       # what was bought before in this round goes on being followed
                if self.is_ip_sharing_refusal(text):
                    self.interaction_refused(jid, ga_id, str(exc), city_id=seller_id, name=str(offer.get("player_name") or ""))
                    continue     # the next seller
                if ("not found" in text or "acima do preco" in text) and retries < OFFER_GONE_RETRIES:
                    retries += 1     # taken or its price went up since it was read: the next seller
                    self.log(jid, "info", f"Mercado geral: oferta de {offer.get('city_name')} mudou ({exc}); proxima")
                    continue
                raise
            bought = getattr(action, "last_purchase", None) or {}
            amount = _to_int(bought.get("amount"), fits)
            paid = _to_int(bought.get("unit_price"), price)
            gold_after = live_gold(client)
            trip_seconds = _to_int(preview.get("total_seconds")) + _to_int(preview.get("travel_seconds"))
            seller = bought.get("seller_player") or offer.get("player_name") or offer.get("city_name") or ""
            self.interaction_sent(jid, ga_id, "trade", city_id=seller_id, name=str(bought.get("seller_player") or offer.get("player_name") or ""),
                                  until_ts=int(time.time()) + trip_seconds + 600 if trip_seconds else None)
            recorded = self.hub.public_market_purchase(order_id, {
                "seller_city_id": seller_id, "seller_city_name": offer.get("city_name", ""), "seller_player": seller,
                "amount": amount, "unit_price": paid, "ships": _to_int(bought.get("ships")),
                "gold_before": gold, "gold_after": gold_after, "arrival_seconds": trip_seconds,
            }) or {}
            self.log(jid, "info", (
                f"Mercado geral: comprado {_fmt(amount)} de {label} de {seller} a {paid} ({_fmt(amount * paid)} de ouro, "
                f"{bought.get('ships', '?')} barco(s))" + (f" para {purpose}" if purpose else "")
                + f" | ida e volta ~{max(1, trip_seconds // 60)} min"
                + ("" if recorded.get("charged", True) else " | o jogo ainda nao cobrou: ouro reservado ate a chegada")
            ))
            out["trips"].append({
                "purchase_id": recorded.get("purchase_id", ""), "amount": amount, "seller_city_id": seller_id,
                "seller": seller, "started_at": int(time.time()), "outbound": _to_int(preview.get("travel_seconds")),
                "total": _to_int(preview.get("total_seconds")), "baseline": baseline,
            })
            out["delays"].append(max(self._POLL_MIN_SECONDS, min(trip_seconds or self._POLL_MAX_SECONDS, self._POLL_MAX_SECONDS)))
            missing -= amount
            spent = (gold - gold_after) if gold_after is not None and gold_after <= gold else amount * paid
            gold = gold_after if gold_after is not None else gold - amount * paid
            left -= max(spent, amount * paid)
        return out

    # ---- N-360: the seller did not deliver ----------------------------------------------------------------------
    def _refunded_trips(self, jid, client, trips: list[dict], buyer_city_id: int, resource_idx: int) -> set[int]:
        """Trips whose ships come back from the seller empty (oldest first, as many as the empty ships seen)."""
        try:
            movements, _ = self._advisor_movements(client, buyer_city_id)
        except Exception as exc:
            logger.debug("Movements not read: %s", exc)
            return set()
        out: set[int] = set()
        by_seller: dict[int, list[dict]] = {}
        for trip in trips:
            by_seller.setdefault(_to_int(trip.get("seller_city_id")), []).append(trip)
        for seller, mine in by_seller.items():
            count = empty_returns(movements, seller, resource_idx)
            for trip in sorted(mine, key=lambda t: _to_int(t.get("started_at")))[:count]:
                out.add(id(trip))
        return out

    # ---- hub reports --------------------------------------------------------------------------------------------
    def _report_trip(self, order_id: str, trip_id: str, data: dict) -> None:
        if not trip_id:
            return
        try:
            self.hub.public_market_purchase_update(order_id, trip_id, data)
        except Exception as exc:
            logger.warning("Public market trip %s not updated: %s", trip_id, exc)

    def _finish(self, order_id: str, status: str, reason: str) -> None:
        try:
            self.hub.public_market_order_finish(order_id, status=status, reason=reason)
        except Exception as exc:
            logger.warning("Public market order %s not finished: %s", order_id, exc)
