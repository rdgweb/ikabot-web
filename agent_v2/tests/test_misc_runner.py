import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_misc_module():
    core_pkg = types.ModuleType("core")
    runner_registry = types.ModuleType("core.runner_registry")
    runner_registry.register_runner = lambda _code: (lambda cls: cls)
    core_pkg.runner_registry = runner_registry

    runners_pkg = types.ModuleType("runners")
    base_mod = types.ModuleType("runners.base")

    class BaseRunner:
        @staticmethod
        def is_network_error(_exc):
            return False

        def network_error_result(self, _job_id, exc, reschedule_seconds=300):
            return RunnerResult(
                success=False,
                reschedule_seconds=reschedule_seconds,
                data={"error": str(exc), "retryable": True},
            )

    class RunnerResult:
        def __init__(self, *args, **kwargs):
            self.success = kwargs.get("success", True)
            self.reschedule_seconds = kwargs.get("reschedule_seconds", 0)
            self.reschedule_inputs = kwargs.get("reschedule_inputs")
            self.data = kwargs.get("data", {})

    base_mod.BaseRunner = BaseRunner
    base_mod.RunnerResult = RunnerResult
    runners_pkg.base = base_mod

    sys.modules.update(
        {
            "core": core_pkg,
            "core.runner_registry": runner_registry,
            "runners": runners_pkg,
            "runners.base": base_mod,
        }
    )

    spec = importlib.util.spec_from_file_location("misc_runner_under_test", ROOT / "runners" / "misc.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


MISC_MODULE = _load_misc_module()
ColonizeRunner = MISC_MODULE.ColonizeRunner
AbandonColonyRunner = MISC_MODULE.AbandonColonyRunner
VacationModeRunner = MISC_MODULE.VacationModeRunner


class _ClientStub:
    def __init__(self, result=None):
        self.result = result or {"ok": True}
        self.preview = {
            "capacity": 0,
            "max_capacity": 5,
            "transporters": 0,
        }
        self.abandon_preview = {
            "city_id": "0",
            "captcha_src": "/captcha",
            "hidden_fields": {"action": "DeleteColony", "cityId": "0"},
        }
        self.account_info = {"player_name": "BlackShadow701"}

    def activate_vacation_mode(self, *, city_id):
        return self.result

    def get_colonization_preview(self, *, source_city_id, island_id, position):
        return {
            **self.preview,
            "source_city_id": str(source_city_id),
            "island_id": str(island_id),
            "position": int(position),
        }

    def start_colonization(self, *, source_city_id, island_id, position, resources=None):
        return {
            "feedback": ["Sua ordem foi executada."],
            "source_city_id": str(source_city_id),
            "island_id": str(island_id),
            "position": int(position),
            "resources": resources or {},
        }

    def get_abandon_colony_preview(self, city_id):
        return {**self.abandon_preview, "city_id": str(city_id)}

    def abandon_colony(self, city_id, *, game_account_id="", captcha_timeout_sec=120):
        return {
            "ok": True,
            "city_id": str(city_id),
            "captcha_solution": "AB12",
            "game_account_id": game_account_id,
            "captcha_timeout_sec": captcha_timeout_sec,
        }


class VacationModeRunnerTests(unittest.TestCase):
    def test_enable_requires_fresh_login_to_be_blocked(self):
        runner = VacationModeRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.hub = types.SimpleNamespace(get_snapshot=lambda **_kwargs: {"cities": [{"id": 39271}]})
        runner.sessions = types.SimpleNamespace(invalidate_game_session=lambda *_args, **_kwargs: None)
        runner.log = lambda *_args, **_kwargs: None
        runner.save_game_client = lambda *_args, **_kwargs: None

        first_client = _ClientStub()
        calls = {"n": 0}

        def fake_get_client(*_args, **kwargs):
            calls["n"] += 1
            if kwargs.get("allow_cached") is False:
                raise Exception("Conta em modo ferias")
            return first_client

        runner.get_or_login_game_client = fake_get_client

        result = runner.execute(
            {
                "job_id": "j1",
                "account_id": "a1",
                "game_account_id": "g1",
                "inputs": {"enable": True},
            }
        )

        self.assertTrue(result.success)
        self.assertTrue(result.data["enabled"])
        self.assertTrue(result.data["confirmed"])
        self.assertEqual(result.data["confirmation"], "fresh_login_blocked")
        self.assertEqual(calls["n"], 2)

    def test_enable_fails_when_fresh_login_still_succeeds(self):
        runner = VacationModeRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.hub = types.SimpleNamespace(get_snapshot=lambda **_kwargs: {"cities": [{"id": 39271}]})
        runner.sessions = types.SimpleNamespace(invalidate_game_session=lambda *_args, **_kwargs: None)
        runner.log = lambda *_args, **_kwargs: None
        runner.save_game_client = lambda *_args, **_kwargs: None

        first_client = _ClientStub()
        second_client = _ClientStub()

        def fake_get_client(*_args, **kwargs):
            if kwargs.get("allow_cached") is False:
                return second_client
            return first_client

        runner.get_or_login_game_client = fake_get_client

        result = runner.execute(
            {
                "job_id": "j1",
                "account_id": "a1",
                "game_account_id": "g1",
                "inputs": {"enable": True},
            }
        )

        self.assertFalse(result.success)
        self.assertEqual(result.data["error"], "vacation_mode_not_confirmed")
        self.assertEqual(result.data["detail"], "fresh_login_still_succeeds")

    def test_disable_fails_when_fresh_login_is_still_blocked(self):
        runner = VacationModeRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.log = lambda *_args, **_kwargs: None
        runner.get_or_login_game_client = lambda *_args, **_kwargs: (_ for _ in ()).throw(Exception("Conta em modo ferias"))

        result = runner.execute(
            {
                "job_id": "j1",
                "account_id": "a1",
                "game_account_id": "g1",
                "inputs": {"enable": False},
            }
        )

        self.assertFalse(result.success)
        self.assertEqual(result.data["error"], "vacation_mode_still_active")


class ColonizeRunnerTests(unittest.TestCase):
    def test_colonize_requires_inputs(self):
        runner = ColonizeRunner()
        runner.log = lambda *_args, **_kwargs: None
        result = runner.execute(
            {
                "job_id": "j1",
                "account_id": "a1",
                "game_account_id": "g1",
                "inputs": {},
            }
        )
        self.assertFalse(result.success)
        self.assertEqual(result.data["error"], "missing_required_inputs")

    def test_colonize_calls_preview_and_start(self):
        runner = ColonizeRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.log = lambda *_args, **_kwargs: None
        runner.save_game_client = lambda *_args, **_kwargs: None
        client = _ClientStub()
        runner.get_or_login_game_client = lambda *_args, **_kwargs: client

        result = runner.execute(
            {
                "job_id": "j1",
                "account_id": "a1",
                "game_account_id": "g1",
                "inputs": {
                    "source_city_id": 39269,
                    "island_id": 4478,
                    "position": 5,
                    "wood": 2250,
                    "wine": 2500,
                },
            }
        )

        self.assertTrue(result.success)
        self.assertGreater(result.reschedule_seconds, 0)
        self.assertEqual(result.data["status"], "founding_started")
        self.assertEqual(result.data["source_city_id"], "39269")
        self.assertEqual(result.data["island_id"], "4478")
        self.assertEqual(result.data["position"], 5)
        self.assertEqual(result.data["resources"], {"wood": 2250, "wine": 2500})
        self.assertEqual(result.data["feedback"], ["Sua ordem foi executada."])
        self.assertEqual(result.reschedule_inputs["_phase"], "wait_founding")


class AbandonColonyRunnerTests(unittest.TestCase):
    def test_abandon_requests_and_waits_for_removal(self):
        runner = AbandonColonyRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.log = lambda *_args, **_kwargs: None
        runner.save_game_client = lambda *_args, **_kwargs: None
        client = _ClientStub()
        runner.get_or_login_game_client = lambda *_args, **_kwargs: client

        original_fetch_owned_cities = MISC_MODULE.fetch_owned_cities
        try:
            MISC_MODULE.fetch_owned_cities = lambda _client: [{"id": 68648, "name": "Polis"}]
            result = runner.execute(
                {
                    "job_id": "j1",
                    "account_id": "a1",
                    "game_account_id": "g1",
                    "inputs": {"city_id": 68648},
                }
            )
        finally:
            MISC_MODULE.fetch_owned_cities = original_fetch_owned_cities

        self.assertTrue(result.success)
        self.assertEqual(result.data["status"], "abandon_requested")
        self.assertEqual(result.reschedule_inputs["_phase"], "wait_removed")

    def test_abandon_completes_when_city_disappears(self):
        runner = AbandonColonyRunner()
        runner.resolve_credentials = lambda *_args, **_kwargs: {"server": "s78-br"}
        runner.log = lambda *_args, **_kwargs: None
        runner.save_game_client = lambda *_args, **_kwargs: None
        client = _ClientStub()
        runner.get_or_login_game_client = lambda *_args, **_kwargs: client

        original_fetch_owned_cities = MISC_MODULE.fetch_owned_cities
        try:
            MISC_MODULE.fetch_owned_cities = lambda _client: [{"id": 101}]
            result = runner.execute(
                {
                    "job_id": "j1",
                    "account_id": "a1",
                    "game_account_id": "g1",
                    "inputs": {"city_id": 68648, "_phase": "wait_removed", "city_name": "Polis"},
                }
            )
        finally:
            MISC_MODULE.fetch_owned_cities = original_fetch_owned_cities

        self.assertTrue(result.success)
        self.assertEqual(result.data["status"], "abandoned")



class CaptchaRefused(Exception):
    pass


class CaptchaUnanswered(Exception):
    pass


class AbandonAskTests(unittest.TestCase):
    """N-450: letters refused by the game are asked of a person; a colony of the cycle is checked and told."""

    CYCLE = {"city_id": "555", "piracy_colony": "c1", "island_id": "4495", "position": 4, "known_towns": ["101"]}

    def run_it(self, answers, inputs=None, towns=("101", "555"), spot="555"):
        self.asked, self.told, self.logs, self.results = [], [], [], []
        client, answers = _ClientStub(), list(answers)

        def abandon(city_id, *, game_account_id="", captcha_timeout_sec=120, ask_person=False):
            self.asked.append((ask_person, captcha_timeout_sec))
            answer = answers.pop(0)
            if answer:
                raise answer("x")
            return {"ok": True, "challenge_id": 42}
        client.abandon_colony = abandon
        client.fetch_island_by_id = lambda island: {"cities": [{"position": 4, "id": spot}]}
        runner = AbandonColonyRunner()
        runner.resolve_credentials = lambda *_a, **_k: {"server": "s78-br"}
        runner.log = lambda jid, level, text: self.logs.append((level, text))
        runner.save_game_client = lambda *_a, **_k: None
        runner.get_or_login_game_client = lambda *_a, **_k: client
        runner.is_network_error = lambda exc: False
        runner.hub = types.SimpleNamespace(piracy_report=lambda ga, job, data: self.told.append(data) or {"ok": True})
        runner.hub.report_captcha_result = lambda pk, ok: self.results.append((pk, ok))
        original = MISC_MODULE.fetch_owned_cities
        MISC_MODULE.fetch_owned_cities = lambda _client: towns() if callable(towns) else [{"id": t, "name": "Polis"} for t in towns]
        try:
            return runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": inputs or {"city_id": "555"}})
        finally:
            MISC_MODULE.fetch_owned_cities = original

    def test_confirmation_requires_a_full_list(self):
        result = self.run_it([CaptchaRefused, CaptchaRefused, None])
        self.assertEqual(self.asked, [(False, 120)] * 3)
        self.assertEqual(result.data["status"], "abandon_requested")
        self.assertEqual(self.results, [])
        for towns in ((), ("101", "555")):
            self.run_it([], result.reschedule_inputs, towns=towns)
            self.assertEqual((self.asked, self.results, self.told), ([], [], []))
        self.run_it([], result.reschedule_inputs, towns=("101",))
        self.assertEqual(self.results, [(42, True)])

    def test_current_city_alone_is_not_proof_of_removal(self):
        inputs = {**self.CYCLE, "_phase": "wait_removed", "_abandon_challenge_id": 42}
        result = self.run_it([], inputs, towns=lambda: MISC_MODULE._parse_related_cities("currentCityId: 101"))
        self.assertEqual(result.data["status"], "waiting_removal")
        self.assertEqual((self.results, self.told, self.asked), ([], [], []))

    def test_person_fallback_preserves_the_special_cycle(self):
        result = self.run_it([CaptchaUnanswered], {**self.CYCLE, "_ask_person": True})
        self.assertEqual((self.asked, result.reschedule_seconds), ([(True, 300)], 7200))
        result = self.run_it([CaptchaRefused] * 3, {"city_id": "555", "_ask_person": True})
        self.assertEqual((len(self.asked), result.success), (3, False))

    def test_both_jobs_retry_then_request_help(self):
        for inputs in (self.CYCLE, {"city_id": "555"}):
            for cycle in range(1, 4):
                result = self.run_it([CaptchaRefused] * 4, inputs)
                self.assertEqual(self.asked, [(False, 120)] * 3)
                self.assertEqual(result.reschedule_seconds, 300)
                inputs = result.reschedule_inputs
                self.assertEqual(inputs["_ask_person"], cycle == 3)
            self.run_it([None], inputs)
            self.assertEqual(self.asked, [(True, 300)])

    def test_no_immediate_repeat_on_timeout_or_missing_town(self):
        result = self.run_it([CaptchaUnanswered], self.CYCLE)
        self.assertEqual((len(self.asked), result.reschedule_seconds), (1, 300))
        towns = iter([[{"id": "101"}, {"id": "555"}], [{"id": "101"}]])
        self.run_it([CaptchaRefused], self.CYCLE, towns=lambda: next(towns))
        self.assertEqual((len(self.asked), len(self.told)), (1, 1))

    def test_only_the_colony_in_its_place_is_abandoned(self):
        for wrong, spot in (({"known_towns": []}, "555"), ({"known_towns": ["555"]}, "555"), ({"position": 9}, "555"), ({}, "556")):
            result = self.run_it([None], {**self.CYCLE, **wrong}, spot=spot)
            self.assertEqual((result.success, self.asked), (False, []), wrong)

    def test_the_hub_is_told_when_the_town_is_gone(self):
        self.run_it([], {"city_id": "555", "_phase": "wait_removed"}, towns=("101",))      # one asked for by hand too
        self.assertEqual(self.told, [{"what": "gone", "town_id": "555"}])
        result = self.run_it([], self.CYCLE, towns=("101",))                                 # gone by hand
        self.assertEqual((result.data["status"], len(self.told), self.asked), ("abandoned", 1, []))
        self.run_it([], self.CYCLE, towns=())                                                # nothing read: not gone
        self.assertEqual(self.told, [])


if __name__ == "__main__":
    unittest.main()
