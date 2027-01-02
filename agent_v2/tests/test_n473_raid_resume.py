"""N-473: a raid cut in the middle looks for its army in the game before sending anything, and a trip without a report no
longer ends the queue."""
import time
import unittest
from unittest.mock import Mock

from runners.plunder import RaidCityRunner

QUEUE = [{"city": "18", "island": "22", "source": "4", "owner": "1"}]


def army(*, back=False, event=3600, mission="plunder", ships=120, ident="9"):
    home, target = {"cityId": "4"}, {"cityId": "17"}
    return {"is_own": True, "is_returning": back, "mission": mission, "event_id": ident, "event_time": int(time.time()) + event,
            "origin": target if back else home, "target": home if back else target, "fleet": {"transport": ships}}


class Base(unittest.TestCase):
    def setUp(self):
        self.raid = RaidCityRunner(Mock(), Mock())
        self.raid.log = Mock()
        self.game = Mock()
        self.game.fetch_combat_reports.return_value = []
        self.raid._get_client = Mock(return_value=self.game)
        self.raid._get_snapshot = Mock(return_value={"cities": [{"id": 4}]})
        self.raid.hub.raid_training.return_value = {}
        self.sent = self.raid._phase_send = Mock(return_value="sent")
        self.island("17", "18")

    def island(self, *cities, state=""):
        self.game.fetch_island_by_id.return_value = {"island_id": "22", "cities": [{"id": c, "owner_id": "1", "state": state} for c in cities]}

    def moving(self, *movements, **more):
        self.game.fetch_military_advisor.return_value = {"movement_details": list(movements), **more}

    def run_it(self, **more):
        inputs = {"target_city_id": "17", "island_id": "22", "source_city_id": "4", "_source_city_id": "4", "raid_position": 1, "raid_queue": QUEUE,
                  "_trips_done": 10, "_shipped_trip": 10, "_last_loot": {"wood": 9}, "_travel_seconds": 3600, "max_trips": 50, **more}
        return self.raid.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": inputs})


class PickUpTests(Base):
    def test_nothing_leaves_while_the_movements_are_not_read(self):
        self.game.fetch_military_advisor.side_effect = OSError("x")
        result = self.run_it(_recovered=1)
        self.assertEqual((result.reschedule_seconds, result.reschedule_inputs["_recovered"]), (300, 1))
        self.game.fetch_military_advisor.side_effect = None
        self.moving(ships_moving=3)                                            # the page said there are, the list came empty
        self.assertEqual(self.run_it(_recovered=1).reschedule_inputs["_recovered"], 1)
        self.sent.assert_not_called()

    def test_an_army_already_at_sea_is_not_sent_twice(self):
        self.moving(army(event=1800, ships=77))
        self.game.fetch_combat_reports.return_value = [{"combat_id": 5}]
        result = self.run_it(_recovered=1)
        got = result.reschedule_inputs
        self.assertAlmostEqual(result.reschedule_seconds, 1920, delta=3)
        self.assertEqual((got["_phase"], got["_recovered"], got["_transporters_sent"], got["_previous_reports"], got["_late"]),
                         ("check_battle", 0, 77, ["5"], 0))
        self.sent.assert_not_called()

    def test_other_troops_of_the_account_on_that_route_make_it_wait(self):
        for movements in ([army(mission="blockade")], [army(), army(ident="10")]):
            self.moving(*movements)
            self.assertEqual(self.run_it(_recovered=1).reschedule_inputs["_recovered"], 1)
        self.sent.assert_not_called()

    def test_with_nobody_at_sea_it_leaves_from_the_port(self):
        self.moving()
        self.assertEqual(self.run_it(_recovered=1), "sent")
        self.assertEqual(self.sent.call_args.args[3]["_recovered"], 0)

    def test_an_army_coming_back_has_its_report_read(self):
        self.moving(army(back=True))
        self.raid._find_latest_combat_report = Mock(return_value={"combat_id": "8", "loot": {"wood": 50}, "total_loot": 50})
        result = self.run_it(_recovered=1, _previous_reports=["6"], _return_combat="7")
        got = result.reschedule_inputs
        self.assertEqual((got["_phase"], got["_trips_done"], got["_return_combat"], got["_return_event"]), ("wait_movements", 11, "8", "9"))
        self.sent.assert_not_called()

    def test_back_home_with_the_report_it_does_not_wait_another_trip(self):
        self.moving()
        self.raid._find_latest_combat_report = Mock(return_value={"combat_id": "8", "loot": {"wood": 50}, "total_loot": 50})
        self.raid._transship = Mock()
        result = self.run_it(_recovered=1, _phase="check_battle", _previous_reports=["7"], _return_eta=0, _transporters_sent=1, _merchant_capacity=50)
        self.raid._transship.assert_called_once()
        self.assertEqual((result.reschedule_inputs["_phase"], result.reschedule_inputs["_late"]), ("send", 0))

    def test_the_return_goes_on_as_it_was(self):
        self.moving()
        result = self.run_it(_recovered=1, _phase="wait_movements", _return_pending=True)
        self.assertEqual((result.reschedule_inputs["_phase"], result.reschedule_inputs["_recovered"]), ("send", 0))


class NoReportTests(Base):
    def setUp(self):
        super().setUp()
        self.raid._find_latest_combat_report = Mock(return_value={"combat_id": "7"})
        self.raid.hub.reset_mock()

    def check(self, **more):
        return self.run_it(**{"_phase": "check_battle", "_previous_reports": ["7"], "_report_attempts": 3, **more})

    def test_a_player_on_vacation_waits_for_the_army_and_calls_the_next(self):
        self.island("17", "18", state="vacation")
        self.moving(army(back=True))
        result = self.check()
        got = result.reschedule_inputs
        self.assertTrue(result.success)
        self.assertEqual((got["_phase"], got["_finish_target"], got["_trips_done"]), ("wait_movements", True, 10))
        self.assertEqual(self.raid.hub.send_notification.call_args.kwargs["title"][:14], "Alvo de férias")
        self.moving()                                                          # home
        result = self.run_it(**{**got, "_return_eta": int(time.time()) - 60, "_return_event": "", "_loading": False})
        self.assertEqual(result.reschedule_inputs, {"_advance_raid": True})

    def test_a_target_still_there_gets_one_more_trip_and_then_the_next_one_comes(self):
        self.moving(army(back=True))
        got = self.check().reschedule_inputs
        self.assertEqual((got["_finish_target"], got["_no_report"]), (False, 1))
        self.moving()
        home = self.run_it(**{**got, "_return_eta": int(time.time()) - 60, "_return_event": "", "_loading": False}).reschedule_inputs
        self.assertEqual((home["_phase"], home["_no_report"]), ("send", 1))
        self.moving(army(back=True))
        self.assertTrue(self.check(_no_report=1).reschedule_inputs["_finish_target"])
        self.assertIn("sem resultado", self.raid.hub.send_notification.call_args.kwargs["title"])

    def test_a_report_that_comes_late_counts(self):
        self.moving(army(back=True))
        got = self.check().reschedule_inputs
        self.game.fetch_combat_reports.return_value = [{"combat_id": 8, "city_id_target": "17"}]
        self.raid._find_latest_combat_report = Mock(return_value={"combat_id": "8", "loot": {"wood": 50}, "total_loot": 50})
        done = self.run_it(**got).reschedule_inputs
        self.assertEqual((done["_trips_done"], done["_no_report"], done["_looted_total"]), (11, 0, 50))

    def test_a_lost_battle_still_stops_it(self):
        self.moving()
        self.raid._find_latest_combat_report = Mock(return_value={"combat_id": "8", "army_lost": True})
        result = self.check()
        self.assertFalse(result.success)
        self.assertFalse(result.reschedule_seconds)


if __name__ == "__main__":
    unittest.main()
