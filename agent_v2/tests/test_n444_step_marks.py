"""N-444: what the plan remembers about a step never hides a building that is still below its target."""

import unittest

from runners import city as city_module

Runner = next(v for v in vars(city_module).values() if isinstance(v, type) and hasattr(v, "_check_step_marks"))


def step(index, building, target, *, mode="upgrade", pos=0, pref=0, slots=("land",)):
    return {"index": index, "city_id": "1", "city_name": "Prismar", "building_id": building, "building_name": building,
            "mode": mode, "building_position": pos, "preferred_position": pref, "target_level": target,
            "slot_types": list(slots)}


def town(*buildings, empty=()):
    return {"id": "1", "name": "Prismar", "buildings": [
        *({"position": p, "building": b, "level": lv} for p, b, lv in buildings),
        *({"position": p, "building": "empty", "type": kind} for p, kind in empty)]}


class StepMarksTests(unittest.TestCase):
    def setUp(self):
        self.runner = Runner.__new__(Runner)
        self.lines = []
        self.runner.log = lambda _jid, _level, message: self.lines.append(message)

    def check(self, city, steps, **inputs):
        plan = self.runner._normalized_plan({"construction_plan_steps": steps})
        marks = self.runner._check_step_marks("j", inputs, [city], plan)
        return marks["skipped_step_indices"], marks["blocked_step_indices"]

    def test_a_standing_building_below_its_target_goes_back(self):
        city = town((17, "pirateFortress", 1), (9, "academy", 12))
        steps = [step(39, "pirateFortress", 17, pos=17), step(40, "academy", 20, pos=9)]
        self.assertEqual(self.check(city, steps, skipped_step_indices=[40], blocked_step_indices=[39]), ([], []))
        self.assertIn("(2)", self.lines[0])
        # the emptied lists are sent, or the hub would keep the old marks
        self.assertEqual(self.runner._step_marks([], []), {"skipped_step_indices": [], "blocked_step_indices": []})

    def test_a_finished_step_stays_done(self):
        city = town((9, "academy", 20))
        self.assertEqual(self.check(city, [step(1, "academy", 20, pos=9)], skipped_step_indices=[1]), ([1], []))
        self.assertEqual(self.lines, [])

    def test_a_new_building_on_another_slot_is_recognised(self):
        city = town((20, "winegrower", 13), (23, "temple", 1), empty=[(24, "dockyard")])
        steps = [step(35, "temple", 25, mode="new", pref=20)]
        self.assertEqual(self.check(city, steps, blocked_step_indices=[35]), ([], []))
        plan = self.runner._normalized_plan({"construction_plan_steps": steps})
        self.assertEqual(self.runner._resolve_step_state(city, plan[0])[:2], (1, 23))
        self.assertEqual(self.runner._pick_pending_step_for_city([city], plan, "1")["next_level"], 2)

    def test_a_second_warehouse_is_not_taken_for_the_first(self):
        city = town((3, "warehouse", 17), (20, "temple", 9))
        plan = self.runner._normalized_plan({"construction_plan_steps": [step(1, "warehouse", 10, mode="new", pref=20)]})
        self.assertEqual(self.runner._resolve_step_state(city, plan[0])[0], 0)

    def test_without_a_slot_it_stays_blocked_until_one_opens(self):
        steps = [step(5, "chronosForge", 1, mode="new", pref=20)]
        full = town((20, "temple", 3), empty=[(24, "dockyard"), (17, "sea")])
        self.assertEqual(self.check(full, steps, blocked_step_indices=[5]), ([], [5]))
        # marked done without being there: not done, just without a slot
        self.assertEqual(self.check(full, steps, skipped_step_indices=[5]), ([], [5]))
        opened = town((20, "temple", 3), empty=[(22, "land")])
        self.assertEqual(self.check(opened, steps, blocked_step_indices=[5]), ([], []))

    def test_a_slot_the_game_refused_is_not_tried_every_cycle(self):
        steps = [step(5, "chronosForge", 1, mode="new", pref=20)]
        city = town((20, "temple", 3), empty=[(22, "land")])
        self.assertEqual(self.check(city, steps, blocked_step_indices=[5], blocked_slots={"1:chronosForge": [22]}), ([], [5]))
        self.assertEqual(self.runner._step_marks([], [5])["blocked_slots"], {"1:chronosForge": [22]})
        more = town((20, "temple", 3), empty=[(22, "land"), (23, "land")])
        self.assertEqual(self.check(more, steps, blocked_step_indices=[5], blocked_slots={"1:chronosForge": [22]}), ([], []))

    def test_a_locked_slot_does_not_count(self):
        city = {**town((20, "temple", 3), empty=[(13, "land")]), "locked_positions": [13]}
        steps = [step(5, "chronosForge", 1, mode="new", pref=20)]
        self.assertEqual(self.check(city, steps, blocked_step_indices=[5]), ([], [5]))

    def test_an_unknown_city_changes_nothing(self):
        steps = [{**step(5, "temple", 9, pos=3), "city_id": "9"}]
        self.assertEqual(self.check(town(), steps, skipped_step_indices=[5]), ([5], []))


if __name__ == "__main__":
    unittest.main()
