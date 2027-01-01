"""N-312/N-317: construction shipments go by merchant ship while the free ones carry them; a freighter only for a
level it reaches in time; a freighter on its way never holds the level that can start."""
import sys
import unittest
from datetime import datetime, timedelta, timezone

from tests.test_construction import CITY_MODULE, ConstructionPlanRunner
from tests.test_construction_window import _Hub, _city, _donor, _plan

ROUTE_TIME = sys.modules["services.route_time"]


def _runner(free_transporters=204, free_freighters=2):
    runner = ConstructionPlanRunner.__new__(ConstructionPlanRunner)
    runner.hub = _Hub()
    runner.logs = []
    runner.log = lambda jid, level, msg: runner.logs.append(msg)
    runner._get_snapshot = lambda jid, ga: {"base_snapshot": {"free_transporters": free_transporters, "free_freighters": free_freighters}}
    return runner


def _near(city):
    """The donor one island away: a merchant ship takes 20 min, a freighter 6h40 plus loading."""
    return {**city, "island_id": 1 if city["id"] == "1" else 2, "x": 10 if city["id"] == "1" else 11, "y": 10}


def _ship(runner, cargo, **kwargs):
    runner._dispatch_transport_shipment(job_id="j1", donor=_near(_donor()), target_city=_near(_city(20)), amounts=cargo,
                                        support_by_city={}, game_account_id="ga", freighter_threshold=30_000,
                                        covered_levels=2, multi_donor=False, **kwargs)
    return [(inputs.get("use_freighters"), sum(inputs.get(k, 0) for k in ("wood", "wine", "marble", "crystal", "sulfur")))
            for code, inputs in runner.hub.spawned if code == 2]


DAYS = 2 * 24 * 3600


class ShipChoiceTests(unittest.TestCase):
    def setUp(self):
        # the shared loader stubs split_shipment as "all by merchant"; here a stand-in of the freighter rule:
        # cargo at or above the threshold goes by freighter when there are free ones
        def split(cargo_by_resource, threshold, free_freighters, **_kw):
            total = sum(cargo_by_resource.values())
            return [(cargo_by_resource, bool(free_freighters) and total >= threshold)]
        original = CITY_MODULE.split_shipment
        CITY_MODULE.split_shipment = split
        self.addCleanup(setattr, CITY_MODULE, "split_shipment", original)
        ROUTE_TIME.forget_all()

    def test_merchant_ships_carry_it_when_there_are_enough(self):
        self.assertEqual(_ship(_runner(), {"wood": 100_000}), [(False, 100_000)])

    def test_something_needed_now_never_goes_by_freighter(self):
        # N-317: no freighter just for the overflow — what the free ships can't take waits for ships to come back
        self.assertEqual(_ship(_runner(free_transporters=100), {"wood": 150_000}), [(False, 150_000)])

    def test_a_freighter_takes_what_ships_cannot_when_it_arrives_before_the_level_needs_it(self):
        runner = _runner(free_transporters=100)
        self.assertEqual(_ship(runner, {"wood": 150_000}, needed_in_seconds=DAYS), [(False, 50_000), (True, 100_000)])
        freighter = [inputs for code, inputs in runner.hub.spawned if inputs.get("use_freighters")][0]
        self.assertGreater(freighter["needed_by_ts"], 0)          # the transport runner checks it on the real ETA

    def test_a_freighter_that_would_arrive_late_does_not_go(self):
        self.assertEqual(_ship(_runner(free_transporters=100), {"wood": 150_000}, needed_in_seconds=3 * 3600),
                         [(False, 150_000)])

    def test_ships_used_earlier_in_the_cycle_are_not_counted_twice(self):
        runner = _runner(free_transporters=100)
        _ship(runner, {"wood": 40_000}, needed_in_seconds=DAYS)
        self.assertEqual(_ship(runner, {"wood": 40_000}, needed_in_seconds=DAYS)[-2:], [(False, 10_000), (True, 30_000)])

    def test_the_urgent_part_takes_the_ships_and_the_level_ahead_the_freighter(self):
        runner = _runner(free_transporters=40)                    # 20.000 by ship
        runner._dispatch_transport_shipment(
            job_id="j1", donor=_near(_donor()), target_city=_near(_city(20)), support_by_city={}, game_account_id="ga",
            freighter_threshold=30_000, parts=[(DAYS, {"wood": 60_000}), (0, {"wood": 20_000})], covered_levels=2)
        shipped = [(inputs["use_freighters"], inputs["wood"]) for code, inputs in runner.hub.spawned]
        self.assertEqual(shipped, [(False, 20_000), (True, 60_000)])


def _levels(*costs_and_hours):
    return [(f"Lv {index + 1}", {"wood": wood, "wine": 0, "marble": 0, "glas": 0, "sulfur": 0}, hours * 3600)
            for index, (wood, hours) in enumerate(costs_and_hours)]


class LevelTimingTests(unittest.TestCase):
    """N-317: each level's part carries when it is needed; what is on its way counts only for the levels it arrives
    before; nothing is asked twice for the same level; the warehouse limits what is brought."""

    def setUp(self):
        self.runner = _runner()
        self.runner._cycle_cities = []
        self.runner._support_entries_by_city = {}
        ROUTE_TIME.forget_all()

    def _on_its_way(self, wood, hours, freighters=True):
        resources = {"wood": wood, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}
        self.runner._support_entries_by_city.setdefault("1", []).append(
            {"to_city": "1", "use_freighters": freighters, "resources": resources, "arrival_seconds": int(hours * 3600)})
        return {"1": dict(resources)}

    def _portions(self, city, levels, support=None):
        return self.runner._transport_portions(job_id="j1", cities=[_near(city), _near(_donor())], city=_near(city),
                                               levels=levels, support_by_city=support or {}, round_to=100)

    def test_a_freighter_hours_away_is_for_the_levels_ahead_and_nothing_is_asked_twice(self):
        support = self._on_its_way(50_000, hours=5)
        portions = self._portions(_city(20, wood=0), _levels((20_000, 10), (30_000, 10)), support)
        # the level that can start now gets its 20.000 by ship; the freighter's 50.000 covers the next level
        self.assertEqual([(deadline, need["wood"]) for deadline, _label, need in portions], [(0, 20_000)])

    def test_a_ship_arriving_soon_counts_for_the_level_that_can_start(self):
        support = self._on_its_way(20_000, hours=0.2, freighters=False)
        self.assertEqual(self._portions(_city(20, wood=0), _levels((20_000, 10)), support), [])

    def _waiting_for_a_ship(self, wood, minutes):
        when = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        resources = {"wood": wood, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}
        self.runner._support_entries_by_city.setdefault("1", []).append(
            {"from_city": "2", "to_city": "1", "use_freighters": False, "resources": resources, "scheduled_for": when})
        return {"1": dict(resources)}

    def test_cargo_still_waiting_for_a_ship_is_not_asked_again(self):
        # N-462: 390 shipments piled up because each cycle found the waiting ones "late" and asked once more
        support = self._waiting_for_a_ship(20_000, minutes=170)
        self.assertEqual(self._portions(_city(20, wood=0), _levels((20_000, 10)), support), [])

    def test_only_what_the_waiting_cargo_does_not_cover_is_asked(self):
        support = self._waiting_for_a_ship(12_000, minutes=170)
        portions = self._portions(_city(20, wood=0), _levels((20_000, 10)), support)
        self.assertEqual([need["wood"] for _d, _l, need in portions], [8_000])

    def test_the_plan_wakes_when_the_first_waiting_cargo_gets_there(self):
        self._waiting_for_a_ship(5_000, minutes=170)
        self._waiting_for_a_ship(5_000, minutes=300)
        self._on_its_way(50_000, hours=2)                       # a freighter is for the levels ahead
        self.assertGreaterEqual(self.runner._support_wake_seconds("1", 1800), 169 * 60)
        self.assertLess(self.runner._support_wake_seconds("1", 1800), 299 * 60)

    def test_the_next_level_is_needed_when_the_one_before_ends(self):
        portions = self._portions(_city(20, wood=0), _levels((20_000, 10), (30_000, 10)))
        self.assertEqual([(deadline, need["wood"]) for deadline, _label, need in portions],
                         [(0, 20_000), (1200 + 10 * 3600, 30_000)])

    def test_a_level_too_big_for_the_warehouse_is_reported_not_asked(self):
        city = {**_city(20, wood=0), "warehouse_capacity": 25_000}
        portions = self._portions(city, _levels((20_000, 10), (30_000, 10)))
        self.assertEqual([need["wood"] for _d, _l, need in portions], [20_000])
        self.assertTrue(any("nao comporta" in line for line in self.runner.logs))

    def test_never_more_than_the_warehouse_holds(self):
        # both levels' cargo would land together by ship: only what fits beside the first level's goes now
        city = {**_city(20, wood=0), "warehouse_capacity": 250_000}
        portions = self._portions(city, _levels((200_000, 10), (200_000, 10)))
        self.assertEqual([need["wood"] for _d, _l, need in portions], [200_000, 50_000])

    def test_when_it_arrives_is_when_the_plan_wakes(self):
        self._on_its_way(9_000, hours=0.5, freighters=False)
        self._on_its_way(50_000, hours=9)
        self.assertEqual(self.runner._support_wake_seconds("1", 3600), 1800)


class ArrivalWorthWaitingTests(unittest.TestCase):
    """What is coming, and for what, is known: only an arrival that brings what is missing holds the request."""

    def setUp(self):
        self.runner = _runner()
        self.arrivals = []
        original = CITY_MODULE.incoming_cargo_to_city
        CITY_MODULE.incoming_cargo_to_city = lambda client, city_id: self.arrivals
        self.addCleanup(setattr, CITY_MODULE, "incoming_cargo_to_city", original)

    def _wait(self, need, support=None):
        return self.runner._arrival_worth_waiting(client=object(), city_id="1", need=need, support_by_city=support or {})

    def test_a_ship_with_other_resources_does_not_hold_it(self):
        self.arrivals = [(600, {"wine": 9_000, "glas": 21_100})]        # the Borneo case: no wood
        wait, why = self._wait({"wood": 17_915})
        self.assertIsNone(wait)
        self.assertIn("wood", why)

    def test_a_ship_bringing_what_is_missing_soon_is_waited_for(self):
        self.arrivals = [(600, {"wood": 20_000})]
        self.assertEqual(self._wait({"wood": 17_915})[0], 600)

    def test_a_freighter_hours_away_is_not_waited_for(self):
        self.arrivals = [(18 * 3600, {"wood": 100_000})]
        self.assertIsNone(self._wait({"wood": 17_915})[0])

    def test_the_plans_own_shipment_already_counted_does_not_hold_it_again(self):
        self.arrivals = [(600, {"wood": 5_000})]                        # the plan's own ship, already taken off
        support = {"1": {"wood": 5_000, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}}
        self.assertIsNone(self._wait({"wood": 12_000}, support)[0])


class PrefetchWithSlowArrivalTests(unittest.TestCase):
    def test_a_freighter_hours_away_does_not_hold_the_request_ahead(self):
        runner = _runner()
        original = CITY_MODULE.incoming_cargo_to_city
        CITY_MODULE.incoming_cargo_to_city = lambda client, city_id: [(18 * 3600, {"wine": 9_000, "glas": 21_100})]
        self.addCleanup(setattr, CITY_MODULE, "incoming_cargo_to_city", original)
        sent = runner._prefetch_window_transport(job={"job_id": "j1", "game_account_id": "ga", "inputs": {}}, client=object(),
                                                 cities=[_city(20, upgrading=True, wood=30_000), _donor()], plan_steps=_plan(),
                                                 support_by_city={}, cost_overrides={})
        self.assertTrue(sent)


if __name__ == "__main__":
    unittest.main()
