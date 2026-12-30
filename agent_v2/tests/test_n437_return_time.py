"""N-437: the point comes back when the city's own trip ends, and the wait follows that hour."""

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
for _name in [n for n in sys.modules if n.split(".")[0] in ("services", "core", "game_client")]:
    if not getattr(sys.modules[_name], "__file__", None):
        del sys.modules[_name]

from services.action_points import MARGIN, give_back_finished, seconds_to_next_point, wait_for_point  # noqa: E402

NOW = 1_000_000


def trip(city, ends, mission="transport", back=False, own=True):
    return {"is_own": own, "mission": mission, "is_returning": back, "event_time": ends, "origin": {"cityId": city}}


def reading(*trips, points=0, most=8):
    return {"movements": {"movement_details": list(trips)},
            "cities": [{"id": 1, "action_points_current": points, "action_points_max": most}]}


class ReturnTimeTests(unittest.TestCase):
    def test_the_first_trip_of_the_city_to_end_says_when(self):
        snap = reading(trip("1", NOW + 900), trip(1, NOW + 300), trip("2", NOW + 10))
        self.assertEqual(seconds_to_next_point(snap, ["1"], NOW), 300 + MARGIN)
        self.assertEqual(seconds_to_next_point(snap, [2, 1], NOW), 10 + MARGIN)
        self.assertIsNone(seconds_to_next_point(snap, ["3"], NOW))

    def test_a_raid_on_its_way_out_gives_no_time_and_one_coming_home_does(self):
        self.assertIsNone(seconds_to_next_point(reading(trip("1", NOW + 300, "plunder")), ["1"], NOW))
        self.assertEqual(seconds_to_next_point(reading(trip("1", NOW + 300, "plunder", back=True)), ["1"], NOW), 300 + MARGIN)

    def test_other_players_trips_and_broken_readings_count_for_nothing(self):
        self.assertIsNone(seconds_to_next_point(reading(trip("1", NOW + 300, own=False)), ["1"], NOW))
        for snap in (None, {}, {"movements": None}, {"movements": {"movement_details": ["x", {"is_own": True, "mission": "transport",
                                                                                            "event_time": "?"}]}}):
            self.assertIsNone(seconds_to_next_point(snap, ["1"], NOW))
            give_back_finished(snap, NOW)

    def test_a_trip_that_ended_after_the_reading_gave_its_point_back(self):
        snap = reading(trip("1", NOW - 600), trip("1", NOW - 5), trip("1", NOW + 600), points=0)
        give_back_finished(snap, NOW)
        self.assertEqual(snap["cities"][0]["action_points_current"], 1)          # the second is still inside the margin
        full = reading(trip("1", NOW - 600), points=8)
        give_back_finished(full, NOW)
        self.assertEqual(full["cities"][0]["action_points_current"], 8)

    def test_the_wait_has_limits_and_falls_back_without_a_reading(self):
        import time
        hub = MagicMock()
        for ends, want in ((30, 60 + 0), (900, 900 + MARGIN), (50_000, 3600)):
            hub.get_snapshot.return_value = reading(trip("1", int(time.time()) + ends))
            self.assertAlmostEqual(wait_for_point(hub, "ga", 1, 1800), max(want, min(3600, ends + MARGIN)), delta=2)
        hub.get_snapshot.return_value = reading()
        self.assertEqual(wait_for_point(hub, "ga", 1, 1800), 1800)
        hub.get_snapshot.side_effect = RuntimeError("off")
        self.assertEqual(wait_for_point(hub, "ga", 1, 1800), 1800)
        self.assertEqual(wait_for_point(hub, "", 1, 600), 600)


if __name__ == "__main__":
    unittest.main()
