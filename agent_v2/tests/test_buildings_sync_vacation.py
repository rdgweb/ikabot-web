"""While the account is on vacation no status check logs in, so the buildings sync waits like every
other job (about 1 h, without an error) instead of asking for a fresh snapshot every 5 min."""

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

from runners.city import MIN_RECHECK_SECONDS, BuildingsSyncRunner  # noqa: E402

JOB = {"job_id": "job-1", "account_id": "acc-1", "game_account_id": "ga-1", "inputs": {}}


class BuildingsSyncVacationTests(unittest.TestCase):
    def setUp(self):
        self.runner = BuildingsSyncRunner.__new__(BuildingsSyncRunner)
        self.runner.log = MagicMock()
        self.runner.hub = MagicMock()
        self.runner._get_snapshot = MagicMock(return_value={"cities": [{"id": "101"}]})
        self.runner.is_snapshot_stale = MagicMock(return_value=True)

    def _vacation(self, on):
        self.runner.hub.get_login_cooldown.return_value = {"vacation": on}

    def _assert_holds(self):
        # the class the runner will import now: other test modules may have reloaded sessions
        from sessions.game_session_service import VACATION_HOLD_SECONDS, VacationHold

        with self.assertRaises(VacationHold) as caught:
            self.runner.execute(JOB)
        self.assertGreaterEqual(caught.exception.delay_seconds, VACATION_HOLD_SECONDS)
        self.assertLessEqual(caught.exception.delay_seconds, VACATION_HOLD_SECONDS + 10 * 60)
        self.runner.hub.get_login_cooldown.assert_called_once_with(game_account_id="ga-1")

    def test_stale_snapshot_on_vacation_waits_about_an_hour(self):
        self._vacation(True)
        self._assert_holds()

    def test_missing_snapshot_on_vacation_waits_about_an_hour(self):
        self._vacation(True)
        self.runner._get_snapshot.return_value = None
        self._assert_holds()

    def test_stale_snapshot_off_vacation_comes_back_in_5_min(self):
        self._vacation(False)
        result = self.runner.execute(JOB)
        self.assertEqual(result.reschedule_seconds, MIN_RECHECK_SECONDS)
        self.assertEqual(result.data, {"status": "stale_snapshot"})

    def test_hub_unreachable_keeps_the_5_min_wait(self):
        self.runner.hub.get_login_cooldown.side_effect = RuntimeError("hub down")
        result = self.runner.execute(JOB)
        self.assertEqual(result.reschedule_seconds, MIN_RECHECK_SECONDS)
        self.assertEqual(result.data, {"status": "stale_snapshot"})


if __name__ == "__main__":
    unittest.main()
