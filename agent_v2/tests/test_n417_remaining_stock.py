"""N-417: the hub says what every account's raids left of the spied stock."""
import unittest
from unittest.mock import Mock

from runners.plunder import RaidCityRunner


def _runner(intel):
    class Hub:
        logs = []

        def get_latest_spy_intel(self, **kwargs):
            return intel

        def report_log(self, job_id, level, msg):
            self.logs.append(msg)

    runner = RaidCityRunner.__new__(RaidCityRunner)
    runner.hub = Hub()
    return runner


class RemainingStockTests(unittest.TestCase):
    def test_what_the_hub_counted_is_not_taken_off_twice(self):
        runner = _runner({"resources": {"wood": 100_000}, "remaining": {"wood": 40_000, "wine": 0}})
        self.assertEqual(runner._size_transporters("j", "ga", "1", {303: 30}, 175, 60_000), 80)

    def test_an_older_hub_keeps_the_job_own_count(self):
        runner = _runner({"resources": {"wood": 100_000}})
        intel = runner._check_remaining_resources("j", "ga", "1")
        self.assertEqual(runner._left(intel, 60_000), 40_000)
        self.assertEqual(runner._left(intel, 160_000), 0)

    def test_a_new_reading_during_the_raid_does_not_lose_the_job_loot_again(self):
        runner = _runner({"resources": {"wood": 90_000}, "remaining": {"wood": 90_000}})
        intel = runner._check_remaining_resources("j", "ga", "1")
        self.assertEqual(runner._left(intel, 80_000), 90_000)

    def _next_trip(self, remaining, **extra):
        raid = RaidCityRunner(Mock(), Mock())
        raid.log = Mock()
        raid._get_snapshot = Mock(return_value={"cities": [{"id": 4}]})
        raid._get_available_units = Mock(return_value={303: 100})
        raid._get_client = Mock(side_effect=RuntimeError("the trip goes on"))
        raid.hub.get_latest_spy_intel.return_value = {"resources": {"wood": 500_000}, "remaining": {"wood": remaining},
                                                     "resources_at": 100}
        result = raid._phase_send("j", "g", "a", {"target_city_id": "17", "source_city_id": "4", "island_id": "22",
                                                  "units": {"303": 30}, "_trips_done": 3, "max_trips": 50,
                                                  "min_resources_to_continue": 5000, **extra})
        return raid, result

    def test_newer_empty_reading_stops_even_without_a_floor(self):
        raid, result = self._next_trip(0, min_resources_to_continue=0,
                                       _raid_load=dict(city="17", full=True, at=99, amount=81000))
        raid._get_client.assert_not_called()
        self.assertTrue(result.success)
        self.assertFalse(result.reschedule_seconds)

    def test_the_raid_ends_when_little_is_left(self):
        raid, result = self._next_trip(4_000)
        self.assertTrue(result.success)
        self.assertFalse(result.reschedule_seconds)
        raid._get_client.assert_not_called()

    def test_the_raid_goes_on_while_there_is_enough(self):
        raid, _ = self._next_trip(6_000)
        raid._get_client.assert_called_once()


if __name__ == "__main__":
    unittest.main()
