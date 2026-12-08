"""A distribution job with only one city marked has nobody to trade with: it stops with a warning
instead of asking for a status check and coming back every 5 min forever."""

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Other test modules leave bare stub packages behind; this one needs the real ones.
for _name in [n for n in sys.modules if n.split(".")[0] in ("game_client", "runners", "core", "services", "sessions")]:
    if not getattr(sys.modules[_name], "__file__", None):
        del sys.modules[_name]

from runners.resources import DistributeResourcesRunner  # noqa: E402


def _job(cities):
    return {
        "job_id": "job-1",
        "account_id": "acc-1",
        "game_account_id": "ga-1",
        "inputs": {"wine": True, "cities": cities, "strategy": "producer_to_non_producer"},
    }


class DistributeNeedsTwoCitiesTests(unittest.TestCase):
    def setUp(self):
        self.runner = DistributeResourcesRunner.__new__(DistributeResourcesRunner)
        self.logs: list[tuple[str, str]] = []
        self.runner.log = lambda _jid, level, message: self.logs.append((level, message))
        self.runner._get_snapshot = MagicMock(return_value=None)
        self.runner._ensure_status_refresh = MagicMock()

    def _assert_stops(self, cities):
        result = self.runner.execute(_job(cities))
        self.assertFalse(result.success)
        self.assertEqual(result.data, {"error": "need_two_cities"})
        self.assertFalse(result.reschedule_seconds)
        self.runner._get_snapshot.assert_not_called()
        self.runner._ensure_status_refresh.assert_not_called()
        self.assertEqual(self.logs[-1][0], "warn")
        self.assertIn("pelo menos duas cidades", self.logs[-1][1])

    def test_one_city_stops_without_status_check(self):
        self._assert_stops(["101"])

    def test_same_city_twice_counts_as_one(self):
        self._assert_stops(["101", 101])

    def test_two_cities_go_on_to_read_the_snapshot(self):
        result = self.runner.execute(_job(["101", "102"]))
        self.runner._get_snapshot.assert_called_once()
        self.assertNotEqual(result.data.get("error"), "need_two_cities")


if __name__ == "__main__":
    unittest.main()
