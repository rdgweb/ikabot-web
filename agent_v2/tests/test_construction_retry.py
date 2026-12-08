"""A construction plan hit by a dropped connection, an expired session or a slow blackbox tries again
in 5-15 min with the state of its steps, instead of stopping until someone clicks Retry."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Other test modules leave bare stub packages behind; this one needs the real ones.
for _name in [n for n in sys.modules if n.split(".")[0] in ("game_client", "runners", "core", "services", "sessions")]:
    if not getattr(sys.modules[_name], "__file__", None):
        del sys.modules[_name]

import requests  # noqa: E402

from runners.city import ConstructionPlanRunner  # noqa: E402


class ConstructionRetryTests(unittest.TestCase):
    def setUp(self):
        self.runner = ConstructionPlanRunner.__new__(ConstructionPlanRunner)
        self.logs: list[tuple[str, str]] = []
        self.runner.log = lambda _jid, level, message: self.logs.append((level, message))
        self.unconfirmed = {"7:2": {"n": 1, "until": 1700000000}}

    def _retry(self, exc, skipped=None, blocked=None):
        return self.runner._retry_after_transient_failure(
            "job-1", exc, list(skipped or []), list(blocked or []), dict(self.unconfirmed))

    def test_dropped_connection_retries_and_keeps_step_state(self):
        result = self._retry(requests.ConnectionError("Connection reset by peer"), skipped=[3], blocked=[5])
        self.assertIsNotNone(result)
        self.assertFalse(result.success)
        self.assertGreaterEqual(result.reschedule_seconds, 300)
        self.assertLessEqual(result.reschedule_seconds, 900)
        self.assertEqual(result.reschedule_inputs, {
            "unconfirmed_steps": self.unconfirmed, "skipped_step_indices": [3], "blocked_step_indices": [5]})
        self.assertTrue(result.data["transient"])

    def test_builtin_reset_and_expired_session_retry(self):
        # the class the runner will import now: other test modules may have reloaded game_client
        from game_client.exceptions import SessionExpiredError

        for exc in (ConnectionResetError(104, "Connection reset by peer"), SessionExpiredError("expired")):
            with self.subTest(exc=type(exc).__name__):
                result = self._retry(exc)
                self.assertIsNotNone(result)
                self.assertEqual(result.reschedule_inputs, {"unconfirmed_steps": self.unconfirmed})

    def test_slow_blackbox_retries(self):
        result = self._retry(RuntimeError("Blackbox nao ficou pronto dentro do limite de tempo"))
        self.assertIsNotNone(result)
        self.assertGreater(result.reschedule_seconds, 0)

    def test_other_errors_still_stop_the_plan(self):
        from game_client.exceptions import LoginError

        for exc in (LoginError("bad password"), ValueError("unexpected page")):
            with self.subTest(exc=type(exc).__name__):
                self.assertIsNone(self._retry(exc))
        self.assertEqual(self.logs, [])

    def test_retry_is_logged_as_warning(self):
        self._retry(requests.Timeout("read timed out"))
        self.assertEqual(len(self.logs), 1)
        level, message = self.logs[0]
        self.assertEqual(level, "warn")
        self.assertIn("Plano de construcao interrompido", message)
        self.assertIn("nova tentativa em", message)


if __name__ == "__main__":
    unittest.main()
