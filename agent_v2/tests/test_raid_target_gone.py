"""N-422: a target the game no longer finds ends its raid and lets the queue go on, instead of failing for good."""
import unittest
from unittest.mock import Mock

from runners.plunder import NOT_FOUND_TRIES, RaidCityRunner
from services.target_presence import says_city_not_found

MESSAGE = "Game error: A cidade desejada não pode ser encontrada (cidade de origem 98011)"
NEXT = [{"city": "18", "island": "22", "source": "4", "owner": "1"}]


class TargetGoneTests(unittest.TestCase):
    def setUp(self):
        self.raid = RaidCityRunner(Mock(), Mock())
        self.raid.log = Mock()
        self.client = Mock()
        self.inp = {"target_city_id": "17", "island_id": "22", "source_city_id": "4", "raid_position": 1, "raid_queue": NEXT}

    def island(self, *cities, island_id="22"):
        self.client.fetch_island_by_id.return_value = {"island_id": island_id, "cities": [{"id": c, "owner_id": "1"} for c in cities]}

    def end(self, **more):
        return self.raid._target_not_found("j", "g", self.client, {**self.inp, **more})

    def send(self, **more):
        self.raid._get_client, self.raid._get_snapshot = Mock(return_value=self.client), Mock(return_value={"cities": []})
        self.raid._auto_select_source_city = Mock(return_value=None)          # what comes next when the target is there
        return self.raid._phase_send("j", "g", "a", {**self.inp, "source_city_id": "", **more})

    def test_nothing_is_sent_to_a_city_that_left(self):
        self.island("18", "19")
        self.assertEqual(self.send().reschedule_inputs, {"_advance_raid": True})
        self.raid.hub.refresh_island.assert_called_once()
        self.raid._auto_select_source_city.assert_not_called()
        self.client.plunder_land.assert_not_called()

    def test_another_owner_ends_it_and_calls_the_fleet_back(self):
        self.island("17")                                                        # owner 1
        self.assertEqual(self.send(target_owner_id="9").reschedule_inputs, {"_advance_raid": True})
        self.assertEqual(self.send(raid_target={"city": "17", "owner": "9"}).reschedule_inputs, {"_advance_raid": True})
        self.assertEqual(self.send(target_owner_id="9", _blockade_origin="4").reschedule_inputs["_phase"], "recall_fleet")

    def test_the_raid_goes_on_when_the_city_is_there_or_the_island_was_not_read(self):
        self.island("17")
        self.send(target_owner_id="1")
        self.client.fetch_island_by_id.side_effect = OSError("x")
        self.send()
        self.assertEqual(self.raid._auto_select_source_city.call_count, 1)

    def test_a_map_that_refuses_the_island_does_not_hide_a_lost_city(self):
        self.island("18")
        self.raid.hub.refresh_island.side_effect = OSError("x")
        self.assertEqual(self.send().reschedule_inputs, {"_advance_raid": True})

    def test_the_message_is_recognised(self):
        self.assertTrue(says_city_not_found(MESSAGE))
        self.assertFalse(says_city_not_found("Game error: Os teus barcos de comércio não têm espaço suficiente"))
        self.assertFalse(says_city_not_found(""))

    def test_a_city_off_the_island_gives_way_to_the_next_one(self):
        self.island("18", "19")
        self.assertEqual(self.end().reschedule_inputs, {"_advance_raid": True})
        self.raid.hub.refresh_island.assert_called_once()

    def test_the_last_one_ends_without_an_error(self):
        self.island("18")
        result = self.end(raid_queue=[])
        self.assertTrue(result.success)
        self.assertFalse(result.reschedule_seconds)

    def test_a_city_still_there_or_an_unread_island_is_tried_a_few_times(self):
        self.island("17", "18")
        first = self.end()
        self.assertEqual((first.reschedule_seconds, first.reschedule_inputs["_not_found"]), (300, 1))
        self.client.fetch_island_by_id.side_effect = OSError("x")
        self.assertEqual(self.end(_not_found=1).reschedule_inputs["_not_found"], 2)
        self.assertEqual(self.end(_not_found=NOT_FOUND_TRIES - 1).reschedule_inputs, {"_advance_raid": True})

    def test_another_island_proves_nothing(self):
        self.island("18", island_id="99")
        self.assertEqual(self.end().reschedule_inputs["_not_found"], 1)


if __name__ == "__main__":
    unittest.main()
