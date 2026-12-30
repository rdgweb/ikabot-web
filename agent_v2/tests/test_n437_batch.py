"""Lote de 30/12: N-437 (pontos de ação), N-398 (custos das unidades), N-384 (Manter não para), N-291 e N-287."""

import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Other test modules leave bare stub packages behind; this one needs the real ones.
for _name in [n for n in sys.modules if n.split(".")[0] in ("game_client", "runners", "core", "services", "sessions")]:
    if not getattr(sys.modules[_name], "__file__", None):
        del sys.modules[_name]

from core.cancellation import JobCancelled  # noqa: E402
from game_client.actions.military import _unit_costs  # noqa: E402
from runners.base import RunnerResult  # noqa: E402
from runners.city import _out_of_action_points  # noqa: E402
from runners.donate_loop import DonateLoopRunner  # noqa: E402
from runners.military import TrainUnitsRunner, _fill_costs, _fit_order, _training_capacity  # noqa: E402
from runners.resources import DistributeResourcesRunner  # noqa: E402

HOPLITE = {"identifier": "phalanx", "unit_type_id": 303, "local_name": "Hoplita",
           "costs": {"citizens": 1, "wood": 27, "sulfur": 30, "upkeep": 3, "completiontime": 71.17}}
COSTS_HTML = """<ul class="resources"><li class="citizens" title="Cidadãos"><span class="textLabel">Cidadãos: </span>1</li>
<li class="wood" title="Material"><span class="textLabel">Material: </span>1.027</li>
<li class="glass"><span class="textLabel">Cristal: </span>300</li>
<li class="upkeep"><span class="textLabel">Manutenção: </span>3</li><li class="time">1m 11s</li></ul>"""


class UnitCostTests(unittest.TestCase):
    def test_the_slider_says_the_cost(self):
        want = {"citizens": 1, "wood": 27, "sulfur": 30, "upkeep": 3}
        self.assertEqual(_unit_costs({"control_data": HOPLITE}, ""), want)
        self.assertEqual(_unit_costs({"control_data": json.dumps(HOPLITE)}, ""), want)
        self.assertEqual(_unit_costs({"control_data": {"costs": {"glass": 300}}}, ""), {"crystal": 300})

    def test_without_a_slider_the_list_is_read_item_by_item(self):
        want = {"citizens": 1, "wood": 1027, "crystal": 300, "upkeep": 3}
        for slider in ({}, {"control_data": "quebrado"}, {"control_data": {"costs": {}}}):
            self.assertEqual(_unit_costs(slider, COSTS_HTML), want)
        self.assertEqual(_unit_costs({}, ""), {})

    def test_a_city_without_the_cost_uses_the_one_another_city_showed(self):
        state = {"units": [{"unit_id": 307, "has_slider": True, "max_build": 500}], "training_queue": [],
                 "resources": {"citizens": 432, "wood": 2380, "sulfur": 90000}}
        capacity = _training_capacity(state)
        _fill_costs({1: capacity, 2: None}, {"307": {"citizens": 5, "wood": 260, "sulfur": 300}})
        fits, left = _fit_order(capacity, {307: 108})
        self.assertEqual((fits, left), ({307: 9}, {307: 99}))


class KeepGoingTests(unittest.TestCase):
    """N-384: a Manter whose cycle fails always has a next cycle, and says so once."""

    def runner(self, outcome):
        runner = TrainUnitsRunner.__new__(TrainUnitsRunner)
        runner.log = MagicMock()
        runner._run = MagicMock(side_effect=outcome if isinstance(outcome, BaseException) else None, return_value=outcome)
        return runner

    def job(self, **inputs):
        return {"job_id": "j", "account_id": "a", "inputs": {"mode": "maintain", "target_garrison": {"303": 5}, **inputs}}

    def test_a_failure_waits_longer_each_time_and_warns_once(self):
        inputs, notices, waits = {}, [], []
        for _ in range(7):
            result = self.runner(RuntimeError("Blackbox nao ficou pronto")).execute(self.job(**inputs))
            inputs = {k: v for k, v in result.reschedule_inputs.items() if k == "_keep_failures"}
            notices.append(not result.success), waits.append(result.reschedule_seconds // 60)
            self.assertEqual(result.reschedule_inputs["target_garrison"], {"303": 5})
        self.assertEqual(waits, [10, 20, 40, 60, 120, 120, 120])
        self.assertEqual(notices, [False, False, False, True, False, False, False])

    def test_a_good_cycle_clears_the_count(self):
        good = RunnerResult(success=True, reschedule_seconds=7200, reschedule_inputs={"mode": "maintain", "_keep_failures": 3})
        self.assertNotIn("_keep_failures", self.runner(good).execute(self.job(_keep_failures=3)).reschedule_inputs)

    def test_what_only_the_user_can_fix_a_cancel_and_a_single_order_stay_as_they_were(self):
        wrong = RunnerResult(success=False, data={"error": "no_cities"})
        self.assertIs(self.runner(wrong).execute(self.job()), wrong)
        with self.assertRaises(JobCancelled):
            self.runner(JobCancelled("fim")).execute(self.job())
        with self.assertRaises(RuntimeError):
            self.runner(RuntimeError("x")).execute(self.job(mode="once"))


class RefusedOrderTests(unittest.TestCase):
    """N-398: the same order the game refused is not sent on every cycle."""

    def cycle(self, inputs, now, accepts=False, quantity=50):
        sent, queues = [], {}

        class Client:
            def fetch_stationed_units(self, *_a):
                return {"counts": {}}

            def fetch_barracks_state(self, city_id, *_a):
                return {"units": [], "training_queue": queues.get(city_id, [])}      # nothing read: the game decides

            def train_units(self, city_id, _position, units, _kind):
                sent.append(dict(units))
                if accepts:
                    queues[city_id] = [{"unit_id": u, "quantity": q} for u, q in units.items()]
                return {"ok": True, "said": "Não há cidadãos suficientes"}

        runner = TrainUnitsRunner.__new__(TrainUnitsRunner)
        runner.hub = MagicMock()
        runner.hub.get_snapshot.return_value = {
            "cities": [{"id": 2, "name": "Adiós", "buildings": [{"building": "barracks", "position": 3}]}], "military": {"by_city": []}}
        runner.logs = []
        runner.log = lambda _j, level, message: runner.logs.append(message)
        for name in ("resolve_credentials", "save_game_client", "checkpoint"):
            setattr(runner, name, MagicMock())
        runner.get_or_login_game_client = lambda *a, **k: Client()
        inputs = {**inputs, "city_ids": ["2"], "target_garrison": {"303": quantity}}
        with patch("runners.military.time.sleep"), patch("runners.military.time.time", return_value=now):
            result = runner._maintain_multi_city("j", "a", "g", inputs, "troops", "selected_uniform", 120)
        return sent, result, runner.logs

    def test_it_waits_longer_at_each_refusal_and_a_new_order_goes_at_once(self):
        start = int(time.time())
        sent, result, logs = self.cycle({}, start)
        self.assertEqual(len(sent), 1)
        self.assertTrue(any("Não há cidadãos suficientes" in line for line in logs), logs)
        kept = result.reschedule_inputs
        sent, result, _logs = self.cycle(kept, start + 3600)
        self.assertEqual(sent, [])
        sent, result, _logs = self.cycle(result.reschedule_inputs, start + 2 * 3600 + 5)
        self.assertEqual(len(sent), 1)
        again = result.reschedule_inputs["_refused_orders"]["2"]
        self.assertEqual((again["tries"], again["next"] - (start + 2 * 3600 + 5)), (2, 4 * 3600))
        sent, _result, _logs = self.cycle(result.reschedule_inputs, start + 3 * 3600, quantity=20)
        self.assertEqual(len(sent), 1)

    def test_an_accepted_order_leaves_no_mark(self):
        _sent, result, _logs = self.cycle({}, int(time.time()), accepts=True)
        self.assertNotIn("_refused_orders", result.reschedule_inputs)


class ActionPointTests(unittest.TestCase):
    """N-437: a city without action points is not asked to send."""

    def test_only_a_reading_of_zero_counts(self):
        self.assertTrue(_out_of_action_points({"action_points_current": 0}))
        self.assertFalse(_out_of_action_points({"action_points_current": 1}))
        self.assertFalse(_out_of_action_points({}))


class ExpansionStartedTests(unittest.TestCase):
    """N-291: another account finished the level between the reading and the donation."""

    def test_it_reads_again_and_waits_for_the_expansion_without_an_error(self):
        runner = DonateLoopRunner.__new__(DonateLoopRunner)
        logs = []
        runner.log = lambda _j, level, message: logs.append((level, message))
        runner.resolve_credentials = MagicMock(return_value={"email": "test"})
        runner.get_or_login_game_client = MagicMock()
        runner.save_game_client = MagicMock()
        runner.hub = MagicMock()
        runner._compute_donation_amount = MagicMock(return_value=100)
        runner._fetch_city_resources = MagicMock(return_value={"wood": 1000})
        runner._reserved_for = MagicMock(return_value=0)
        runner._schedule_modify_restore = MagicMock(return_value=None)
        client = runner.get_or_login_game_client.return_value
        client.donate.side_effect = RuntimeError("A sua Pedreira se encontra em expansão.")
        job = {"job_id": "j", "account_id": "a", "inputs": {"city_id": "123", "donation_type": "wood", "donation_method": 2,
                                                            "method_value": 25, "random_wait_minutes": 0}}
        free = {"remaining": 10000, "is_upgrading": False, "island_id": "77"}
        busy = {**free, "is_upgrading": True, "countdown_text": "1h 30m", "seconds_until_finish": 5400, "finish_at_ts": int(time.time()) + 5400}
        with patch("runners.donate_loop.fetch_donation_project_state", side_effect=[free, busy, busy]), \
                patch("runners.donate_loop.fetch_worker_baseline"), patch("runners.donate_loop.fetch_city_context", return_value={}):
            result = runner.execute(job)
        client.donate.assert_called_once()
        self.assertTrue(result.success, result.data)
        self.assertGreater(result.reschedule_seconds, 0)
        self.assertFalse([m for level, m in logs if level == "error"], logs)
        self.assertTrue(any("entrou em expansão" in m for _l, m in logs), logs)


class CitiesGoneTests(unittest.TestCase):
    """N-287: one fresh reading, then no more logins for cities that are not there."""

    def runner(self, cities):
        runner = DistributeResourcesRunner.__new__(DistributeResourcesRunner)
        runner.hub = MagicMock()
        runner.log = MagicMock()
        runner._get_snapshot = MagicMock(return_value={"cities": cities, "updated_at": "2099-01-01T00:00:00+00:00"})
        runner._ensure_status_refresh = MagicMock()
        return runner

    def test_it_checks_once_and_then_waits(self):
        job = {"job_id": "j", "account_id": "a", "game_account_id": "g",
               "inputs": {"wine": True, "cities": ["1", "2"], "strategy": "producer_to_non_producer"}}
        runner = self.runner([{"id": 1, "name": "Uma"}])
        first = runner.execute(job)
        self.assertEqual(first.data["status"], "insufficient_cities", first.data)
        runner._ensure_status_refresh.assert_called_once()

        runner = self.runner([{"id": 1, "name": "Uma"}])
        second = runner.execute({**job, "inputs": first.reschedule_inputs})
        self.assertEqual((second.data["status"], second.data["missing"]), ("cities_gone", ["2"]))
        runner._ensure_status_refresh.assert_not_called()
        self.assertGreaterEqual(second.reschedule_seconds, 3600)
        self.assertEqual(second.reschedule_inputs["cities"], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
