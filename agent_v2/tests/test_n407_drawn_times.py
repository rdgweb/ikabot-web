"""N-407: the drawn times never add logins, never check the wine before the ship arrives and never come earlier
than what a recurring action asked for."""

import random
import unittest

import job_executor
from runners.auth import DailyLoginRunner, _drawn_daily_delay, _next_daily_delay
from runners.monitoring import MIN_RECHECK_SECONDS, AlertWineRunner

DAY = 24 * 3600


def runs_per_day(days=2000, drawn=True):
    now, runs = 900, 0
    while now < days * DAY:
        runs += 1
        left = DAY - now % DAY
        delay, kind = _next_daily_delay(left, sweep_interval_hours=4, sweep_before_reset_minutes=30,
                                        reschedule_margin_minutes=15, fallback_interval_hours=24)
        now += _drawn_daily_delay(delay, kind, reset_in=left) if drawn else delay
    return runs / days


class DailyLoginTests(unittest.TestCase):
    def test_the_action_still_runs_the_daily_login(self):
        from core.runner_registry import get_runner
        self.assertIs(get_runner(6), DailyLoginRunner)

    def test_no_more_logins_a_day_than_with_fixed_times(self):
        random.seed(407)
        self.assertTrue(6.6 <= runs_per_day() <= runs_per_day(drawn=False))

    def test_every_day_has_a_run_after_the_reset_and_one_before_the_next(self):
        random.seed(1)
        for _ in range(3000):
            left = random.randint(80 * 60, DAY)
            delay, kind = _next_daily_delay(left, sweep_interval_hours=4, sweep_before_reset_minutes=30,
                                            reschedule_margin_minutes=15, fallback_interval_hours=24)
            drawn = _drawn_daily_delay(delay, kind, reset_in=left)
            self.assertEqual(kind, "sweep")
            self.assertLessEqual(drawn, max(600, left - 30 * 60))


class JitterTests(unittest.TestCase):
    def test_only_later_and_at_most_fifteen_minutes(self):
        for _ in range(500):
            self.assertTrue(0 <= job_executor._reschedule_jitter(1002, 12 * 3600) <= 900)
        self.assertEqual(job_executor._reschedule_jitter(701, 3600), 0)      # the attack alert keeps its time
        self.assertEqual(job_executor._reschedule_jitter(1002, 60), 0)


class WineTests(unittest.TestCase):
    def draw(self, seconds, **kw):
        runner = object.__new__(AlertWineRunner)
        return [runner._apply_random_variation(seconds, variation_seconds=900, **kw)[0] for _ in range(500)]

    def test_a_city_close_to_the_minimum_only_earlier(self):
        self.assertLessEqual(max(self.draw(7200, urgent=True)), 7200)

    def test_never_before_the_ship_arrives(self):
        self.assertGreaterEqual(min(self.draw(7200, urgent=False, arrival=True, arrival_in=6600)), 6600)
        self.assertGreaterEqual(min(self.draw(7200, urgent=True, arrival=True, arrival_in=6600)), 6600)

    def test_never_below_the_minimum_and_small_waits_move_little(self):
        got = self.draw(2400, urgent=False)
        self.assertGreaterEqual(min(got), MIN_RECHECK_SECONDS)
        self.assertLessEqual(max(got), 3000)


if __name__ == "__main__":
    unittest.main()
