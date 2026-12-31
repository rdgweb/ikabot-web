"""N-309: a construction plan holds, in each city, the next two levels it will build — also while the
building is being upgraded, and across steps when one ends."""
import unittest

from tests.test_construction import CITY_MODULE, ConstructionPlanRunner


def _rows(first, last, wood=1000):
    return [{"level": level, "costs": {"wood": wood * level, "wine": 0, "marble": 10 * level, "glas": 0, "sulfur": 0}}
            for level in range(first, last + 1)]


def _city(shrine_level, upgrading=False, wood=67_924, marble=67_657):
    return {"id": "1", "name": "Reinhardt", "wood": wood, "wine": 0, "marble": marble, "crystal": 0, "sulfur": 0,
            "buildings": [
                {"building": "shrineOfOlympus", "level": shrine_level, "position": 5, "is_upgrading": upgrading},
                {"building": "warehouse", "level": 10, "position": 6},
            ]}


def _plan(shrine_target=30):
    return [
        {"index": 1, "city_id": "1", "building_id": "shrineOfOlympus", "building_name": "Santuário",
         "building_position": 5, "mode": "upgrade", "target_level": shrine_target, "level_rows": _rows(1, 30)},
        {"index": 2, "city_id": "1", "building_id": "warehouse", "building_name": "Armazém",
         "building_position": 6, "mode": "upgrade", "target_level": 12, "level_rows": _rows(1, 12, wood=100)},
    ]


class ReservationWindowTests(unittest.TestCase):
    def setUp(self):
        self.runner = ConstructionPlanRunner.__new__(ConstructionPlanRunner)

    def _levels(self, city, plan):
        window = self.runner._construction_window_levels(cities=[city], city=city, city_id="1", plan_steps=plan, cost_overrides={})
        return [(step["building_id"], level) for step, level, _costs in window]

    def test_a_building_being_upgraded_keeps_the_two_levels_after_the_one_in_progress(self):
        self.assertEqual(self._levels(_city(20, upgrading=True), _plan()), [("shrineOfOlympus", 22), ("shrineOfOlympus", 23)])
        reserved = self.runner._build_live_construction_reservations(cities=[_city(20, upgrading=True, wood=30_000)], plan_steps=_plan())
        self.assertEqual(reserved["1"]["wood"], {"reserved_local": 30_000, "shortfall": 22_000 + 23_000 - 30_000})
        self.assertEqual(reserved["1"]["marble"], {"reserved_local": 450, "shortfall": 0})

    def test_an_idle_building_holds_its_next_two_levels(self):
        self.assertEqual(self._levels(_city(20), _plan()), [("shrineOfOlympus", 21), ("shrineOfOlympus", 22)])

    def test_the_window_runs_into_the_next_step_when_one_ends(self):
        self.assertEqual(self._levels(_city(29), _plan()), [("shrineOfOlympus", 30), ("warehouse", 11)])
        self.assertEqual(self._levels(_city(29, upgrading=True), _plan()), [("warehouse", 11), ("warehouse", 12)])

    def test_a_priority_counts_only_up_to_its_level(self):
        """N-446: the palace put first up to 6 held, and asked the other cities for, its level 7 too."""
        def plan(until):
            rows = _plan()
            rows[1].update(priority_order=1, priority_level=until)
            return rows
        self.assertEqual(self._levels(_city(20), plan(11)), [("warehouse", 11), ("shrineOfOlympus", 21)])
        self.assertEqual(self._levels(_city(20), plan(12)), [("warehouse", 11), ("warehouse", 12)])
        going = _city(20)
        going["buildings"][1]["is_upgrading"] = True                            # already paid: the priority is over
        self.assertEqual(self._levels(going, plan(11)), [("shrineOfOlympus", 21), ("shrineOfOlympus", 22)])

    def test_what_comes_after_is_what_the_plan_would_choose(self):
        self.runner._reservation_queue = ("smart", [])
        plan = _plan()
        plan[0].update(priority_order=1, priority_level=21)
        plan.append({"index": 3, "city_id": "1", "building_id": "museum", "building_name": "Museu", "building_position": 7, "mode": "new",
                     "preferred_position": 7, "target_level": 3, "level_rows": _rows(1, 3, wood=10)})
        self.assertEqual(self._levels(_city(20), plan), [("shrineOfOlympus", 21), ("museum", 1)])
        self.runner._reservation_queue = ("fifo", [3])                          # without a slot: not that one
        self.assertEqual(self._levels(_city(20), plan), [("shrineOfOlympus", 21), ("shrineOfOlympus", 22)])
        self.runner._build_live_construction_reservations(cities=[_city(20)], plan_steps=plan)
        self.assertEqual(self.runner._window_steps, {"1": [[1, 21], [1, 22]]})

    def test_a_city_with_nothing_left_holds_nothing(self):
        city = _city(30)
        city["buildings"][1]["level"] = 12
        self.assertEqual(self.runner._build_live_construction_reservations(cities=[city], plan_steps=_plan()), {})

    def test_stock_is_counted_once_and_what_is_on_its_way_lowers_the_shortfall(self):
        reserved = self.runner._build_live_construction_reservations(
            cities=[_city(20, wood=10_000)], plan_steps=_plan(),
            support_by_city={"1": {"wood": 20_000, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}})
        self.assertEqual(reserved["1"]["wood"], {"reserved_local": 10_000, "shortfall": 21_000 + 22_000 - 10_000 - 20_000})



class _Hub:
    def __init__(self):
        self.spawned = []

    def spawn_job(self, job_id, action_code, inputs):
        self.spawned.append((action_code, inputs))


def _donor(wood=400_000, glas=0):
    return {"id": "2", "name": "Winston", "wood": wood, "wine": 0, "marble": 0, "crystal": glas, "sulfur": 0, "buildings": []}


class WindowTransportTests(unittest.TestCase):
    """N-310: what a city lacks for its next two levels is asked for at the end of the cycle, not only when a
    level can't be started."""

    def setUp(self):
        self.runner = ConstructionPlanRunner.__new__(ConstructionPlanRunner)
        self.runner.hub = _Hub()
        self.runner.log = lambda *args, **kwargs: None
        self.incoming = None
        module = CITY_MODULE
        self._original = module.incoming_cargo_to_city
        # a ship arriving soon with wood, when self.incoming is set
        module.incoming_cargo_to_city = lambda client, city_id: [(self.incoming, {"wood": 5_000})] if self.incoming else []
        self.addCleanup(setattr, module, "incoming_cargo_to_city", self._original)

    def _run(self, cities, inputs=None, support=None):
        job = {"job_id": "j1", "game_account_id": "", "inputs": {"auto_transport": True, **(inputs or {})}}
        support = support if support is not None else {}
        sent = self.runner._prefetch_window_transport(job=job, client=object(), cities=cities, plan_steps=_plan(),
                                                      support_by_city=support, cost_overrides={})
        return sent, [inputs for code, inputs in self.runner.hub.spawned if code == 2]

    def test_a_building_in_progress_gets_the_next_two_levels_sent_now(self):
        sent, shipments = self._run([_city(20, upgrading=True, wood=30_000), _donor()])
        self.assertTrue(sent)
        self.assertEqual(len(shipments), 1)
        self.assertEqual((shipments[0]["from_city"], shipments[0]["to_city"]), ("2", "1"))
        self.assertEqual(shipments[0]["wood"], 22_000 + 23_000 - 30_000)

    def test_what_is_already_on_its_way_is_not_asked_again(self):
        sent, shipments = self._run([_city(20, upgrading=True, wood=30_000), _donor()],
                                    support={"1": {"wood": 15_000, "wine": 0, "marble": 0, "crystal": 0, "sulfur": 0}})
        self.assertFalse(sent)
        self.assertEqual(shipments, [])

    def test_a_city_with_a_ship_arriving_waits_for_it(self):
        self.incoming = 600
        sent, shipments = self._run([_city(20, upgrading=True, wood=30_000), _donor()])
        self.assertFalse(sent)
        self.assertEqual(shipments, [])

    def test_nothing_is_sent_with_automatic_transport_off(self):
        sent, shipments = self._run([_city(20, upgrading=True, wood=30_000), _donor()], inputs={"auto_transport": False})
        self.assertFalse(sent)
        self.assertEqual(shipments, [])

    def test_a_city_that_has_enough_asks_nothing(self):
        sent, shipments = self._run([_city(20, upgrading=True, wood=50_000), _donor()])
        self.assertFalse(sent)
        self.assertEqual(shipments, [])


if __name__ == "__main__":
    unittest.main()
