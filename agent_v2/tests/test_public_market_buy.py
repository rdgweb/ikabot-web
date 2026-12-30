"""N-350/N-354: the general market purchase job (812) buys from as many sellers as the free merchant ships and the
gold allow, follows every trip until it arrives, sends each city of the order what it lacks, and stops with the reason
when the account is closed, the gold is at its reserve or no offer of an unregistered player is within the price."""
import importlib.util
import sys
import types
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WOOD = 0


def _load():
    """runners/market.py and runners/market_public_buy.py with light stubs, every module put back afterwards (other
    tests import the real packages)."""
    registry = types.ModuleType("core.runner_registry")
    registry.register_runner = lambda _code: (lambda cls: cls)
    core_pkg = types.ModuleType("core")
    core_pkg.runner_registry = registry
    market_actions = types.ModuleType("game_client.actions.market")
    market_actions.BuyAction = market_actions.CreateOfferAction = object
    html_parser = types.ModuleType("game_client.parsers.html_parser")
    html_parser.GamePageParser = type("GamePageParser", (), {"extract_action_request": lambda self, html: ""})
    base = types.ModuleType("runners.base")

    class RunnerResult:
        def __init__(self, *args, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    base.BaseRunner = type("BaseRunner", (), {})
    base.RunnerResult = RunnerResult
    transport = types.ModuleType("services.resource_transport")
    for name in ("_parse_free_transporters", "_parse_ship_capacity", "_parse_transport_times",
                 "estimate_incoming_transport_wait_seconds", "fetch_city_state"):
        setattr(transport, name, lambda *a, **k: None)
    services = types.ModuleType("services")
    services.__path__ = [str(ROOT / "services")]          # N-437: action_points is pure arithmetic, the real one
    sessions = types.ModuleType("sessions.game_session_service")
    sessions.LoginCooldownActive = type("LoginCooldownActive", (Exception,), {})
    stubs = {"core": core_pkg, "core.runner_registry": registry,
             "game_client": types.ModuleType("game_client"), "game_client.actions": types.ModuleType("game_client.actions"),
             "game_client.actions.market": market_actions, "game_client.parsers": types.ModuleType("game_client.parsers"),
             "game_client.parsers.html_parser": html_parser, "runners": types.ModuleType("runners"),
             "runners.base": base, "services": services,
             "services.resource_transport": transport, "sessions": types.ModuleType("sessions"),
             "sessions.game_session_service": sessions}
    saved = {name: sys.modules.get(name) for name in [*stubs, "runners.market"]}
    sys.modules.update(stubs)
    try:
        modules = {}
        for name, file in (("runners.market", "market.py"), ("public_buy_under_test", "market_public_buy.py")):
            spec = importlib.util.spec_from_file_location(name, ROOT / "runners" / file)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            modules[name] = module
    finally:
        sys.modules.pop("public_buy_under_test", None)
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return modules["public_buy_under_test"]


MODULE = _load()


def _offer(city_id, price, amount, player="Fulano"):
    return {"city_id": city_id, "city_name": f"C{city_id}", "player_name": player, "unit_price": price,
            "amount": amount, "distance": 2, "offer_type": 444, "resource_idx": WOOD}


class _Game:
    def __init__(self, offers, *, gold=1_000_000, ships_room=10 ** 9, ship_capacity=500, movements=None):
        self.offers = offers
        self.movements = movements or []
        self.gold = gold
        self.ships_room = ships_room
        self.ship_capacity = ship_capacity
        self.bought = []
        self.sent = []

    def modules(self):
        game = self

        class MarketScanAction:
            def __init__(self, client):
                pass

            def search(self, city_id, bo_pos, resource_idx, *, offer_type=444, max_pages=5):
                return {"offers": list(game.offers), "max_range": 9}

        class BuyAction:
            def __init__(self, client):
                self.last_purchase = None

            def execute(self, *, seller_city_id, amount, max_unit_price=0, **_kwargs):
                if getattr(game, "points", None) is not None:
                    if game.points <= 0:
                        raise RuntimeError("Server errors for action transportOperations&function="
                                           "buyGoodsAtAnotherBranchOffice: ['A cidade não tem mais pontos de ação disponíveis!']")
                    game.points -= 1
                offer = next(o for o in game.offers if o["city_id"] == seller_city_id)
                game.bought.append((seller_city_id, amount, offer["unit_price"]))
                game.gold -= amount * offer["unit_price"]
                game.ships_room -= amount
                self.last_purchase = {"amount": amount, "unit_price": offer["unit_price"], "ships": -(-amount // 500),
                                      "seller_player": offer["player_name"]}

        class Plan:
            total_dispatched = 0

        def prepare_transport(client, *, from_city_id, to_city_id, requested):
            plan = Plan()
            plan.total_dispatched = sum(requested.values())
            game.sent.append((from_city_id, to_city_id, dict(requested)))
            return plan

        market = types.ModuleType("game_client.actions.market")
        market.BuyAction = BuyAction
        scan = types.ModuleType("game_client.actions.market_scan")
        scan.MarketScanAction, scan.OFFER_TYPE_SELL = MarketScanAction, 444
        transport = types.ModuleType("services.resource_transport")
        transport.estimate_next_ship_availability = lambda client, use_freighters=None: {"wait_seconds": 900}
        transport.fetch_city_state = lambda client, city_id: types.SimpleNamespace(available_resources={"wood": 1000})
        transport.prepare_transport = prepare_transport
        transport.submit_transport = lambda client, plan: {"ok": True}
        return {"game_client.actions.market": market, "game_client.actions.market_scan": scan,
                "services.resource_transport": transport}


class _Hub:
    def __init__(self, *, total=5000, targets=None, delivered=0, bought=0, status="open", **terms):
        self.terms = {"open": True, "internal_open": True, "max_price": 0, "min_gold": 0, **terms}
        self.registered = set()
        self.taken, self.set_aside = {}, set()
        self.order = {"status": status, "amount_target": total, "amount_bought": bought, "amount_delivered": delivered,
                      "buyer_city_id": 10, "purpose": "Esconderijo Lv 11 em Porto",
                      "targets": targets if targets is not None else [{"city_id": 10, "city_name": "Porto", "need": 3000, "sent": 0}]}
        self.purchases, self.updates, self.finished, self.scans = [], [], [], []

    def get_public_market_order(self, order_id):
        return dict(self.order)

    def get_public_market_terms(self, ga):
        return self.terms

    def allowed_public_offers(self, *, game_account_id, offers):
        return [o["city_id"] for o in offers if o["city_id"] not in self.registered]

    def public_offer_limits(self, *, game_account_id, offers, resource_idx):
        allowed = [o["city_id"] for o in offers if o["city_id"] not in self.registered | self.set_aside]
        return {"allowed_city_ids": allowed, "taken": self.taken, "set_aside": sorted(self.set_aside)}

    def save_public_market_scan(self, *, game_account_id, job_id, scans):
        self.scans.append(scans)

    def public_market_purchase(self, order_id, data):
        self.purchases.append(data)
        self.order["amount_bought"] += data["amount"]
        return {"purchase_id": f"p{len(self.purchases)}", "charged": True}

    def public_market_purchase_update(self, order_id, trip_id, data):
        self.updates.append((trip_id, data))
        if data.get("status") == "delivered":
            self.order["amount_delivered"] += 2000
        if data.get("status") == "refunded":            # N-360: the hub takes the trip off what was bought
            self.order["amount_bought"] -= 2000
            self.set_aside.add(50)

    def public_market_order_finish(self, order_id, *, status, reason=""):
        self.finished.append((status, reason))


def _runner(game, hub, arrival=None):
    runner = MODULE.PublicMarketBuyRunner.__new__(MODULE.PublicMarketBuyRunner)
    runner.hub = hub
    runner.logs = []
    runner.log = lambda jid, level, msg: runner.logs.append(msg)
    runner.resolve_credentials = lambda *a, **k: {"email": "x"}
    runner.get_or_login_game_client = lambda *a, **k: object()
    runner.save_game_client = lambda *a, **k: None
    runner._preview_purchase_eta = lambda client, **kw: {
        "free_transporters": max(0, game.ships_room) // game.ship_capacity, "ship_capacity": game.ship_capacity,
        "travel_seconds": 600, "total_seconds": 900, "queue_seconds": 0, "loading_seconds": 300}
    runner._advisor_movements = lambda client, buyer_city_id: (game.movements, 0)
    runner._check_purchase_arrival_status = lambda **kw: arrival or {"state": "pending", "mode": "outbound", "delay_seconds": 300}
    return runner


def _job(**inputs):
    base = {"public_order_id": "o1", "resource_idx": WOOD, "buyer_city_id": 10, "buyer_city_name": "Porto",
            "target_city_id": 10, "target_city_name": "Porto", "buyer_branchoffice_pos": 4, "amount_total": 5000,
            "amount_needed": 3000}
    return {"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": {**base, **inputs}}


def _trip(pid="p1", amount=2000, seller=50):
    return {"purchase_id": pid, "amount": amount, "seller_city_id": seller, "seller": "x", "started_at": 1,
            "outbound": 600, "total": 900, "baseline": 0}


def _run(game, hub, job, arrival=None):
    with patch.dict(sys.modules, game.modules()), patch.object(MODULE, "live_gold", lambda client: game.gold):
        return _runner(game, hub, arrival).execute(job)


ARRIVED = {"state": "arrived", "mode": "trade_advisor", "evidence": "ok"}


class HelperTests(unittest.TestCase):
    def test_cheapest_allowed_within_the_price(self):
        offers = [_offer(1, 5, 100), _offer(2, 9, 100), _offer(3, 7, 100), _offer(4, 30, 100)]
        self.assertEqual(MODULE.pick_offer(offers, {2, 3, 4}, 0)["city_id"], 3)        # 1 is registered in the hub
        self.assertEqual(MODULE.pick_offer(offers, {4}, 20), None)                       # above the price

    def test_a_trip_goes_to_what_each_city_still_lacks(self):
        targets = [{"city_id": 10, "need": 900}, {"city_id": 11, "need": 1500, "sent": 500}, {"city_id": 12, "need": 3000}]
        self.assertEqual(MODULE.split_to_targets(2000, 10, targets), {11: 1000, 12: 1000})


class PurchaseTests(unittest.TestCase):
    def test_one_seller_is_not_enough_so_it_buys_from_the_next(self):
        game, hub = _Game([_offer(50, 8, 3000), _offer(52, 9, 9000), _offer(51, 6, 9000)]), _Hub()
        hub.registered = {51}                                   # cheaper, but an account of the hub
        result = _run(game, hub, _job())
        self.assertEqual(game.bought, [(50, 3000, 8), (52, 2000, 9)])
        self.assertEqual([t["seller_city_id"] for t in result.reschedule_inputs["trips"]], [50, 52])
        self.assertEqual(hub.scans[0][0]["resources"], [WOOD])     # the general market page gets what was read

    def test_buys_only_what_the_free_ships_carry(self):
        game, hub = _Game([_offer(50, 8, 3000), _offer(52, 9, 9000)], ships_room=2000), _Hub()
        result = _run(game, hub, _job())
        self.assertEqual(game.bought, [(50, 2000, 8)])
        self.assertEqual(len(result.reschedule_inputs["trips"]), 1)

    def test_a_trip_that_arrives_goes_on_to_the_cities_and_the_rest_is_bought(self):
        targets = [{"city_id": 10, "city_name": "Porto", "need": 1000, "sent": 0},
                   {"city_id": 11, "city_name": "Vila", "need": 1500, "sent": 0},
                   {"city_id": 12, "city_name": "Ilha", "need": 500, "sent": 0}]
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub(targets=targets, bought=2000)
        result = _run(game, hub, _job(trips=[_trip()]), arrival=ARRIVED)
        self.assertEqual(hub.updates[0][1]["forwarded_to"], {"11": 1500, "12": 500})
        self.assertEqual(game.sent, [(10, 11, {"wood": 1500}), (10, 12, {"wood": 500})])
        self.assertEqual(game.bought, [(50, 3000, 8)])            # the other 3.000 of the 5.000
        self.assertEqual(len(result.reschedule_inputs["trips"]), 1)

    def test_the_last_trip_ends_the_order(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub(bought=5000, delivered=3000)
        result = _run(game, hub, _job(trips=[_trip("p2")]), arrival=ARRIVED)
        self.assertEqual(hub.finished[0][0], "done")
        self.assertEqual(game.bought, [])
        self.assertFalse(getattr(result, "reschedule_seconds", None))

    def test_trips_at_sea_wait_without_buying_twice(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub(bought=5000)
        result = _run(game, hub, _job(trips=[_trip("p1", 3000), _trip("p2", 2000, 52)]))
        self.assertEqual((result.reschedule_seconds, game.bought, len(result.reschedule_inputs["trips"])), (300, [], 2))

    def test_a_trip_followed_by_the_previous_agent_keeps_being_followed(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub(bought=5000)
        result = _run(game, hub, _job(purchase_monitor_mode="await_arrival", trip_purchase_id="p9", trip_amount=5000,
                                      trip_seller_city_id=50))
        self.assertEqual(result.reschedule_inputs["trips"][0]["purchase_id"], "p9")
        self.assertNotIn("purchase_monitor_mode", result.reschedule_inputs)

    def test_no_free_ships_waits_for_them(self):
        game, hub = _Game([_offer(50, 8, 9000)], ships_room=0), _Hub()
        result = _run(game, hub, _job())
        self.assertEqual((result.data["status"], game.bought, hub.finished), ("waiting_ships", [], []))

    def test_the_gold_reserve_limits_and_stops(self):
        game, hub = _Game([_offer(50, 10, 9000)], gold=120_000), _Hub(min_gold=100_000)
        _run(game, hub, _job())
        self.assertEqual(game.bought, [(50, 2000, 10)])
        game2, hub2 = _Game([_offer(50, 10, 9000)], gold=100_000), _Hub(min_gold=100_000)
        _run(game2, hub2, _job())
        self.assertEqual((game2.bought, hub2.finished[0][0]), ([], "stopped"))

    def test_closed_account_or_no_offer_stops_with_the_reason(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub(open=False)
        _run(game, hub, _job())
        self.assertEqual(hub.finished, [("cancelled", "conta fechada para o mercado geral")])
        game, hub = _Game([_offer(50, 30, 9000)]), _Hub(max_price=20)
        _run(game, hub, _job())
        self.assertEqual(hub.finished, [("stopped", "sem oferta de madeira ate 20 de ouro por unidade")])


def _back_from(seller, wood=None, cargo=True):
    """A trade movement of ours coming back from the seller (N-360)."""
    move = {"isOwnArmyOrFleet": True, "event": {"missionText": "Trocar(Comprar) (Voltar)", "isFleetReturning": True},
            "origin": {"cityId": 10}, "target": {"cityId": seller}}
    if cargo:
        move["resources"] = [{"cssClass": "resource_icon wood", "amount": str(wood)}] if wood else []
    return move


class ActionPointsTests(unittest.TestCase):
    """N-365: no action point left in the buying city is a wait, never a failed purchase."""

    def test_no_point_waits_with_the_same_purchase_and_nothing_fails(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub()
        game.points = 0
        result = _run(game, hub, _job())
        self.assertTrue(result.success)
        self.assertEqual((game.bought, hub.finished), ([], []))
        self.assertEqual(result.reschedule_seconds, 600)
        self.assertEqual(result.reschedule_inputs["action_points_retry_count"], 1)

    def test_what_was_bought_before_the_points_ran_out_is_followed(self):
        game, hub = _Game([_offer(50, 8, 2000), _offer(52, 9, 9000)]), _Hub()
        game.points = 1
        result = _run(game, hub, _job())
        self.assertEqual(game.bought, [(50, 2000, 8)])
        self.assertEqual([t["seller_city_id"] for t in result.reschedule_inputs["trips"]], [50])
        self.assertEqual(hub.finished, [])

    def test_while_waiting_for_points_the_trips_are_followed_without_buying(self):
        game, hub = _Game([_offer(52, 9, 9000)]), _Hub()
        result = _run(game, hub, _job(trips=[_trip()], action_points_retry_count=2, action_points_until=int(time.time()) + 900))
        self.assertEqual(game.bought, [])
        self.assertTrue(result.success)
        self.assertLessEqual(result.reschedule_seconds, 900)

    def test_after_many_hours_without_points_the_purchase_stops(self):
        game, hub = _Game([_offer(50, 8, 9000)]), _Hub()
        game.points = 0
        result = _run(game, hub, _job(action_points_retry_count=12))
        self.assertEqual(hub.finished[0][0], "failed")
        self.assertIn("sem pontos de ação", hub.finished[0][1])


class SellerRefundTests(unittest.TestCase):
    """N-360: a seller that does not deliver -- the ships come back empty, the game gives the gold back."""

    def test_ships_back_empty_mark_the_trip_refunded_and_it_buys_from_another_seller(self):
        game = _Game([_offer(50, 8, 9000), _offer(52, 9, 9000)], movements=[_back_from(50)])
        hub = _Hub(bought=2000)
        result = _run(game, hub, _job(trips=[_trip()]))
        self.assertEqual(hub.updates, [("p1", {"status": "refunded"})])
        self.assertEqual(game.bought, [(52, 5000, 9)])            # 50 set aside; the whole 5.000 again
        self.assertNotIn("failed", hub.finished and hub.finished[0][0] or "")
        self.assertEqual([t["seller_city_id"] for t in result.reschedule_inputs["trips"]], [52])

    def test_ships_back_loaded_keep_the_usual_follow_up(self):
        game = _Game([_offer(50, 8, 9000)], movements=[_back_from(50, wood=2000)])
        hub = _Hub(bought=5000)
        result = _run(game, hub, _job(trips=[_trip()]))
        self.assertEqual((hub.updates, game.bought, len(result.reschedule_inputs["trips"])), ([], [], 1))

    def test_one_lot_loaded_and_one_empty_is_not_guessed(self):
        moves = [_back_from(50, wood=2000), _back_from(50)]
        self.assertEqual(MODULE.empty_returns(moves, 50, WOOD), 0)
        self.assertEqual(MODULE.empty_returns([_back_from(50), _back_from(50)], 50, WOOD), 2)
        self.assertEqual(MODULE.empty_returns([_back_from(50, cargo=False)], 50, WOOD), 0)   # no cargo list: unknown
        self.assertEqual(MODULE.empty_returns([_back_from(51)], 50, WOOD), 0)

    def test_what_is_ours_already_is_taken_off_the_listing(self):
        offers = [_offer(50, 8, 5000), _offer(52, 9, 9000)]
        self.assertEqual([(o["city_id"], o["amount"]) for o in MODULE.without_taken(offers, {"50": 5000, "52": 4000})],
                         [(52, 5000)])
        game, hub = _Game(offers), _Hub()
        hub.taken = {"50": 5000}                                  # another order bought this lot a minute ago
        _run(game, hub, _job())
        self.assertEqual(game.bought, [(52, 5000, 9)])


if __name__ == "__main__":
    unittest.main()
