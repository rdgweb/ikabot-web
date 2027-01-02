import importlib.util
import sys
import types
import unittest
import unittest.mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_piracy_runner_module():
    core_pkg = types.ModuleType("core")
    runner_registry = types.ModuleType("core.runner_registry")
    runner_registry.register_runner = lambda _code: (lambda cls: cls)
    core_pkg.runner_registry = runner_registry

    game_client_pkg = types.ModuleType("game_client")
    exceptions_mod = types.ModuleType("game_client.exceptions")

    class CaptchaRequiredError(Exception):
        pass

    class FortressUnread(Exception):
        def __init__(self, came):
            super().__init__(f"a tela da fortaleza veio sem os dados ({came})")
            self.came = came

    exceptions_mod.CaptchaRequiredError = CaptchaRequiredError
    exceptions_mod.FortressUnread = FortressUnread
    game_client_pkg.exceptions = exceptions_mod

    runners_pkg = types.ModuleType("runners")
    base_mod = types.ModuleType("runners.base")

    class BaseRunner:
        # N-377: the interaction rule of the real base runner (no hub here: always allowed)
        @staticmethod
        def is_ip_sharing_refusal(message):
            return "partilha de ip" in str(message or "").casefold()

        def interaction_gate(self, *args, **kwargs):
            return None

        def interaction_sent(self, *args, **kwargs):
            return None

        def interaction_refused(self, *args, **kwargs):
            return 600

    class RunnerResult:
        def __init__(self, *args, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

    base_mod.BaseRunner = BaseRunner
    base_mod.RunnerResult = RunnerResult
    runners_pkg.base = base_mod

    misc_mod = types.ModuleType("runners.misc")
    for _helper in ("fetch_city_payload", "fetch_owned_cities"):
        setattr(misc_mod, _helper, lambda *args, **kwargs: None)
    runners_pkg.misc = misc_mod

    demolish_mod = types.ModuleType("game_client.actions.demolish")
    demolish_mod.DemolishBuildingAction = lambda client: client

    sys.modules.update(
        {
            "core": core_pkg,
            "core.runner_registry": runner_registry,
            "game_client": game_client_pkg,
            "game_client.exceptions": exceptions_mod,
            "game_client.actions": types.ModuleType("game_client.actions"),
            "game_client.actions.demolish": demolish_mod,
            "runners": runners_pkg,
            "runners.base": base_mod,
            "runners.misc": misc_mod,
        }
    )

    spec = importlib.util.spec_from_file_location("piracy_runner_under_test", ROOT / "runners" / "piracy.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


PIRACY_MODULE = _load_piracy_runner_module()
PiracyMissionRunner = PIRACY_MODULE.PiracyMissionRunner


class PiracyMissionRunnerTests(unittest.TestCase):
    def test_capture_gain_uses_previous_active_mission_baseline(self):
        gain = PiracyMissionRunner._capture_gain_since_last_mission(
            {"last_capture_points": 5000, "last_time_remaining": 1800},
            5800,
        )
        self.assertEqual(gain, 800)

    def test_capture_gain_ignores_first_idle_observation(self):
        gain = PiracyMissionRunner._capture_gain_since_last_mission(
            {"last_capture_points": 5000, "last_time_remaining": 0},
            5800,
        )
        self.assertEqual(gain, 0)

    def test_capture_gain_never_returns_negative_values(self):
        gain = PiracyMissionRunner._capture_gain_since_last_mission(
            {"last_capture_points": 5800, "last_time_remaining": 1800},
            5000,
        )
        self.assertEqual(gain, 0)

    def test_started_mission_keeps_active_baseline_for_next_run(self):
        state_inputs = {
            "last_capture_points": 5800,
            "last_time_remaining": 0,
        }
        new_time_remaining = 1800
        next_inputs = {
            **state_inputs,
            "last_time_remaining": new_time_remaining,
        }
        gain = PiracyMissionRunner._capture_gain_since_last_mission(
            next_inputs,
            6600,
        )
        self.assertEqual(gain, 800)


class PiracyStatsAndFinalPhaseTests(unittest.TestCase):
    def test_totals_without_a_start_begin_again_together(self):
        window = PiracyMissionRunner._stats_window({"total_crew_converted": 2747, "total_missions_started": 15}, 1000)
        self.assertEqual(window, {"piracy_stats_since": 1000, "total_crew_converted": 0, "total_missions_started": 0})

    def test_totals_with_a_start_are_kept(self):
        inputs = {"piracy_stats_since": 500, "total_crew_converted": 113, "total_missions_started": 1}
        self.assertEqual(PiracyMissionRunner._stats_window(inputs, 1000), inputs)

    def test_final_phase_counts_down_from_the_ranking_reading(self):
        inputs = {"final_phase_enabled": True, "final_phase_hours": 48,
                  "piracy_highscore_time_left": 50 * 3600, "piracy_highscore_updated_at": 1000}
        self.assertIsNone(PiracyMissionRunner._final_phase_left(inputs, 1000))               # 50 h left
        self.assertEqual(PiracyMissionRunner._final_phase_left(inputs, 1000 + 3 * 3600), 47 * 3600)
        self.assertIsNone(PiracyMissionRunner._final_phase_left(inputs, 1000 + 51 * 3600))   # the ranking turned

    def test_final_phase_off_or_without_ranking(self):
        self.assertIsNone(PiracyMissionRunner._final_phase_left({"final_phase_hours": 48, "piracy_highscore_time_left": 10,
                                                                 "piracy_highscore_updated_at": 1}, 2))
        self.assertIsNone(PiracyMissionRunner._final_phase_left({"final_phase_enabled": True}, 2))


if __name__ == "__main__":
    unittest.main()


class CaptchaBackoffTests(unittest.TestCase):
    def test_backoff_grows_and_is_capped(self):
        delays = [PIRACY_MODULE._captcha_backoff_seconds(streak) for streak in (1, 2, 3, 4, 5, 6, 50)]
        self.assertEqual(delays, [300, 600, 1200, 2400, 3600, 3600, 3600])

    def test_backoff_tolerates_bad_streak_values(self):
        self.assertEqual(PIRACY_MODULE._captcha_backoff_seconds(0), 300)
        self.assertEqual(PIRACY_MODULE._captcha_backoff_seconds(None), 300)


class MonthPlanTests(unittest.TestCase):
    """N-211: the month's plan — the hub's route comes first (outside the ranking too), the same lobby is never
    raided, and every outcome goes back to the hub."""

    def _runner(self, config=None, next_payload=None):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        self.reports, self.logs = [], []
        runner.hub = types.SimpleNamespace(
            get_piracy_next=lambda game_account_id: next_payload or {"route": None, "hold": False},
            report_piracy_route=lambda route_id, status, message="": self.reports.append((route_id, status, message)),
        )
        runner.get_agent_config = lambda: config or {"accounts": []}
        runner.log = lambda jid, level, text: self.logs.append((level, text))
        return runner

    def _route(self, **extra):
        return {"route_id": "r1", "target_game_account_id": "ga-target", "raider_lobby": "L1", "target_lobby": "L2",
                "stage": 1, "week": 1, "player_name": "Alvo", "target_city_id": "123", "target_island_id": "45", **extra}

    def test_same_lobby_is_refused_by_the_hub_ids_or_the_agent_config(self):
        self.assertTrue(self._runner()._same_lobby("ga-raider", self._route(target_lobby="L1")))
        self.assertFalse(self._runner()._same_lobby("ga-raider", self._route()))
        config = {"accounts": [{"game_accounts": [{"id": "ga-raider"}, {"id": "ga-target"}]}]}
        self.assertTrue(self._runner(config=config)._same_lobby("ga-raider", self._route()))

    def test_plan_next_survives_the_hub(self):
        runner = self._runner(next_payload={"route": self._route(), "hold": True, "share_percent": 10, "share_every_hours": 24})
        plan = runner._plan_next("ga")
        self.assertTrue(plan["hold"])
        self.assertFalse(plan["convert_all"])
        self.assertEqual((plan["route"]["route_id"], plan["share_percent"]), ("r1", 10))

        def boom(game_account_id):
            raise RuntimeError("hub fora")

        runner.hub.get_piracy_next = boom
        plan = runner._plan_next("ga")
        # N-216: no answer = keep the points this round (no raid, no conversion)
        self.assertEqual((plan["route"], plan["hold"], plan["convert_all"], plan["share_percent"]), (None, True, False, 0))

    def test_direct_raid_from_the_fortress_or_none(self):
        runner = self._runner()
        runner.is_network_error = lambda exc: False
        client = types.SimpleNamespace(start_piracy_raid=lambda **kw: {"ok": True, "time_remaining": 900, **kw})
        raid = runner._direct_raid("j", client, "77", self._route())
        self.assertEqual((raid["source_city_id"], raid["destination_city_id"]), ("77", "123"))
        client.start_piracy_raid = lambda **kw: {"ok": False}
        self.assertIsNone(runner._direct_raid("j", client, "77", self._route()))

        def out_of_reach(**kw):
            raise RuntimeError("modal")

        client.start_piracy_raid = out_of_reach
        self.assertIsNone(runner._direct_raid("j", client, "77", self._route()))

    def test_share_conversion_takes_only_the_share(self):
        runner = self._runner()
        converted = []
        client = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: converted.append((city_id, crew)))
        runner._share_convert("j", client, "77", {"conversion_factor": 10}, 5000, 10)
        self.assertEqual(converted, [("77", 50)])                  # 10% of 5000 = 500 points = 50 crew
        runner._share_convert("j", client, "77", {"conversion_factor": 10}, 50, 10)
        self.assertEqual(len(converted), 1)                         # 5 points make no crew


class MonthPlanConversionTests(unittest.TestCase):
    """N-211: what an account of the plan may convert — never above the crew its raider still beats; a passer
    converts what it lacks to beat its origins."""

    def _runner(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log = lambda jid, level, text: None
        self.converted = []
        self.client = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: self.converted.append(crew))
        return runner

    def test_the_share_stops_at_the_cap(self):
        runner = self._runner()
        state = {"conversion_factor": 10, "complete_crew_points": 29900}
        self.assertEqual(runner._share_convert("j", self.client, "1", state, 20000, 10, crew_cap=30000), 100)
        self.assertEqual(runner._share_convert("j", self.client, "1", {**state, "complete_crew_points": 30000}, 20000, 10, crew_cap=30000), 0)
        self.assertEqual(runner._share_convert("j", self.client, "1", state, 20000, 10), 200)   # no cap: the whole share
        self.assertEqual(self.converted, [100, 200])

    def test_a_passer_converts_what_it_lacks(self):
        runner = self._runner()
        state = {"conversion_factor": 10, "complete_crew_points": 30000}
        self.assertEqual(runner._floor_convert("j", self.client, "1", state, 50000, 31000), 1000)
        # N-218: what it has does not reach it: nothing (half a way does not raid, and it would only spend the points)
        self.assertEqual(runner._floor_convert("j", self.client, "1", state, 5000, 31000), 0)
        self.assertEqual(runner._floor_convert("j", self.client, "1", state, 50000, 29000), 0)


class PlanRouteAtTests(unittest.TestCase):
    def test_plan_next_reads_when_the_raid_is(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.hub = types.SimpleNamespace(get_piracy_next=lambda game_account_id: {"route": None, "hold": False, "route_at": 1800000000})
        self.assertEqual(runner._plan_next("ga")["route_at"], 1800000000)
        runner.hub = types.SimpleNamespace(get_piracy_next=lambda game_account_id: {"route": None})
        self.assertEqual(runner._plan_next("ga")["route_at"], 0)


class DirectRaidConfirmTests(unittest.TestCase):
    """The game does not always confirm the raid in words: a ship that left means the raid went."""

    def test_a_busy_ship_confirms_the_raid(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log = lambda jid, level, text: None
        runner.is_network_error = lambda exc: False
        client = types.SimpleNamespace(start_piracy_raid=lambda **kw: {"ok": False},
                                       get_piracy_state=lambda city_id: {"time_remaining": 2500})
        raid = runner._direct_raid("j", client, "77", {"target_city_id": "1", "target_island_id": "2"})
        self.assertEqual((raid["ok"], raid["time_remaining"]), (True, 2500))
        client.get_piracy_state = lambda city_id: {"time_remaining": 0}
        self.assertIsNone(runner._direct_raid("j", client, "77", {"target_city_id": "1", "target_island_id": "2"}))


class ColonyGoneTests(unittest.TestCase):
    """N-211 (22/11): the temporary colony abandoned by hand: the job no longer tries to abandon a town that is gone."""

    def test_gone_only_when_the_list_was_read(self):
        original = PIRACY_MODULE.fetch_owned_cities
        try:
            PIRACY_MODULE.fetch_owned_cities = lambda client: [{"id": "37430"}, {"id": "11"}]
            self.assertTrue(PiracyMissionRunner._colony_gone(object(), 96517))
            self.assertFalse(PiracyMissionRunner._colony_gone(object(), 37430))
            PIRACY_MODULE.fetch_owned_cities = lambda client: []
            self.assertFalse(PiracyMissionRunner._colony_gone(object(), 96517))      # nothing read: not gone
            PIRACY_MODULE.fetch_owned_cities = lambda client: (_ for _ in ()).throw(RuntimeError("rede"))
            self.assertFalse(PiracyMissionRunner._colony_gone(object(), 96517))
        finally:
            PIRACY_MODULE.fetch_owned_cities = original


class HubSilentTests(unittest.TestCase):
    """N-216 (23/11): no answer from the hub = keep the points this round (never the job's own convert-all)."""

    def test_no_answer_holds(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)

        class Hub:
            def get_piracy_next(self, game_account_id):
                raise RuntimeError("hub fora")

        runner.hub = Hub()
        plan = runner._plan_next("ga")
        self.assertEqual((plan["hold"], plan["convert_all"], plan["share_percent"], plan["crew_floor"], plan["route"]),
                         (True, False, 0, None, None))


class CrewBonusConvertTests(unittest.TestCase):
    """N-218: the held points add up to 1.400 of strength (7.000 points or more); converting takes it away."""

    def _runner(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.logs = []
        runner.log = lambda jid, level, text: runner.logs.append(text)
        return runner

    PLAN = {"bonus_max": 1400, "bonus_full": 7000, "base_cap": None}

    def test_the_passer_converts_only_what_is_above_the_bonus_limit(self):
        runner, converted = self._runner(), []

        class Game:
            def convert_piracy_points(self, city_id, crew):
                converted.append(crew)

        # 20.000 points (bonus 1.400) and base 100: strength 1.500; to reach 2.000 it needs 500 crew = 5.000 points
        state = {"conversion_factor": 10, "complete_crew_points": 1500}
        self.assertEqual(runner._floor_convert("j", Game(), "1", state, 20000, 2000, dict(self.PLAN)), 500)
        self.assertEqual(converted, [500])
        # 8.000 points: only 1.000 are above the limit (100 crew); below it each point converted lowers the strength
        converted.clear()
        state = {"conversion_factor": 10, "complete_crew_points": 1500}
        self.assertEqual(runner._floor_convert("j", Game(), "1", state, 8000, 1700, dict(self.PLAN)), 0)
        self.assertEqual(converted, [])
        self.assertIn("nem convertendo", runner.logs[-1])

    def test_the_share_never_takes_the_base_above_the_hub_limit(self):
        runner, converted = self._runner(), []

        class Game:
            def convert_piracy_points(self, city_id, crew):
                converted.append(crew)

        state = {"conversion_factor": 10, "complete_crew_points": 1500}       # 20.000 points: base 100
        plan = dict(self.PLAN, base_cap=150)
        self.assertEqual(runner._share_convert("j", Game(), "1", state, 20000, 10, None, plan), 50)
        self.assertEqual(converted, [50])

    def test_the_conversion_time(self):
        self.assertEqual(PiracyMissionRunner._conversion_seconds({"conversion_time_base": 60, "conversion_time_per_unit": 3}, 100), 360)


class PeriodSwitchTests(unittest.TestCase):
    """N-224: day 08-22 with 1h missions, night with 8h: the mission ends by the switch — the biggest that fits."""

    CFG = {"schedule_by_time": True, "day_start_hour": 8, "day_end_hour": 22, "day_mission_level": 9, "night_mission_level": 15}

    def at(self, hour, minute=0):
        from datetime import datetime as _dt
        return _dt(2026, 11, 25, hour, minute, 30)

    def test_seconds_to_the_switch_both_sides_and_over_midnight(self):
        left = PIRACY_MODULE._seconds_to_switch
        self.assertEqual(left(self.CFG, self.at(6)), 2 * 3600 - 30)        # night -> 08:00
        self.assertEqual(left(self.CFG, self.at(21, 30)), 30 * 60 - 30)   # day -> 22:00
        self.assertEqual(left(self.CFG, self.at(23)), 9 * 3600 - 30)       # after midnight -> 08:00
        self.assertIsNone(left({"day_start_hour": 8, "day_end_hour": 8}, self.at(6)))

    def test_the_biggest_mission_that_fits(self):
        fit, left = PIRACY_MODULE._fitting_level, PIRACY_MODULE._seconds_to_switch
        self.assertEqual(fit(15, 17, left(self.CFG, self.at(22))), 15)     # 22:00: the 8h night mission
        self.assertEqual(fit(15, 17, left(self.CFG, self.at(6))), 11)      # 06:00: 2h, up to 08:00 (not 8h)
        self.assertEqual(fit(9, 17, left(self.CFG, self.at(21, 30))), 7)   # 21:30: 30 min, not 1h into the night
        self.assertEqual(fit(9, 17, left(self.CFG, self.at(10))), 9)       # the middle of the day: the configured 1h
        self.assertEqual(fit(15, 9, left(self.CFG, self.at(22))), 9)       # the fortress caps it
        self.assertIsNone(fit(15, 17, 60 - PIRACY_MODULE.SWITCH_TOLERANCE - 1))   # nothing fits: wait
        self.assertEqual(fit(9, 17, None), 9)                              # not by time: as configured


class FreshNumbersTests(unittest.TestCase):
    """N-254: the agent sends the strength and points it has just read; the hub decides on them."""

    def test_plan_next_sends_the_numbers_of_now(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        asked = []

        class Hub:
            def get_piracy_next(self, game_account_id, crew=None, points=None):
                asked.append((game_account_id, crew, points))
                return {"route": {"route_id": "r1", "convert_points": 5000}, "hold": True}

        runner.hub = Hub()
        plan = runner._plan_next("ga", 1500, 20000)
        self.assertEqual(asked, [("ga", 1500, 20000)])
        self.assertEqual(plan["route"]["convert_points"], 5000)


class BonusStepTests(unittest.TestCase):
    """Measured 25/11: the bonus is all or nothing — 1.400 from 7.000 points, 0 below."""

    def test_all_or_nothing(self):
        plan = {"bonus_max": 1400, "bonus_full": 7000}
        self.assertEqual([PiracyMissionRunner._bonus(p, plan) for p in (0, 5769, 6999, 7000, 40000)], [0, 0, 0, 1400, 1400])

    def test_below_the_limit_converting_only_adds(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log = lambda *a, **k: None
        converted = []

        class Game:
            def convert_piracy_points(self, city_id, crew):
                converted.append(crew)

        state = {"conversion_factor": 10, "complete_crew_points": 100}      # 5.000 points: no bonus, base 100
        plan = {"bonus_max": 1400, "bonus_full": 7000, "base_cap": None}
        self.assertEqual(runner._floor_convert("j", Game(), "1", state, 5000, 400, plan), 300)


class PlanTurnFieldsTests(unittest.TestCase):
    """N-255: the passer's conversion ahead and the drawn share come from the hub."""

    def test_plan_next_reads_the_new_fields(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.hub = types.SimpleNamespace(get_piracy_next=lambda game_account_id: {
            "route": None, "hold": True, "share_percent": 3, "share_jitter": [2, 1],
            "preconvert_points": 3330, "preconvert_target": "LordDarkness"})
        plan = runner._plan_next("ga")
        self.assertEqual((plan["share_jitter"], plan["preconvert_points"], plan["preconvert_target"]), ([2, 1], 3330, "LordDarkness"))


class ConvertCheckedTests(unittest.TestCase):
    """N-263: a conversion is checked against the game's answer — the Carcereiro (26/11) logged 17.900 points
    converted and waited 212 min for a conversion that never happened (it had been raided just before)."""

    def _runner(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.logs = []
        runner.log = lambda jid, level, text: runner.logs.append((level, text))
        runner.is_network_error = lambda exc: False
        return runner

    def test_the_points_left_say_whether_it_came_in(self):
        runner, sink = self._runner(), {}
        game = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: {
            "capture_points": 8062, "crew_points": 2560, "complete_crew_points": 4000})
        self.assertEqual(runner._convert_checked("j", game, "1", 1790, 25962, 10, sink), 1790)
        self.assertEqual(sink["last_capture_points"], 8062)

    def test_nothing_taken_is_no_conversion(self):
        runner, sink = self._runner(), {}
        game = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: {
            "capture_points": 1131, "crew_points": 770, "complete_crew_points": 2210})
        # it held 1.131 (raided just before): the 17.900 asked could not leave
        self.assertEqual(runner._convert_checked("j", game, "1", 1790, 25962, 10, sink), 0)
        self.assertEqual(sink["last_capture_points"], 1131)
        self.assertIn("não entrou", runner.logs[-1][1])
        game = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: {},
                                     get_piracy_state=lambda city_id: {"capture_points": 25962})
        self.assertEqual(runner._convert_checked("j", game, "1", 1790, 25962, 10, {}), 1790)   # N-441: they leave when it ends


class SentSecondsTests(unittest.TestCase):
    def test_the_hub_hears_when_the_raid_lands(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        sent = []
        runner.hub = types.SimpleNamespace(report_piracy_route=lambda route_id, status, message="", **kw: sent.append((status, kw)))
        runner.log = lambda jid, level, text: None
        runner._report_route("j", "r1", "sent", "assalto direto da fortaleza", seconds=900)
        runner._report_route("j", "r1", "done", "ganhou")
        self.assertEqual(sent, [("sent", {"seconds": 900}), ("done", {})])


class CrewPlanNextTests(unittest.TestCase):
    """N-263: the hub says how much is still to convert until the passer day, and by when."""

    def test_plan_next_reads_the_crew_plan(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.hub = types.SimpleNamespace(get_piracy_next=lambda game_account_id: {
            "route": None, "hold": True, "convert_total": 7220, "convert_by": 1800000000})
        plan = runner._plan_next("ga")
        self.assertEqual((plan["convert_total"], plan["convert_by"]), (7220, 1800000000))
        runner.hub = types.SimpleNamespace(get_piracy_next=lambda game_account_id: {"route": None, "hold": True})
        self.assertIsNone(runner._plan_next("ga")["convert_total"])            # no passer day ahead: the daily share

    def test_the_daily_share_is_a_part_at_each_mission(self):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log = lambda jid, level, text: None
        converted = []
        client = types.SimpleNamespace(convert_piracy_points=lambda city_id, crew: converted.append(crew))
        # 3% a day over a 1 h mission is 0,125% of 40.000 = 50 points = 5 crew
        runner._share_convert("j", client, "1", {"conversion_factor": 10}, 40000, 3 * 3600 / 86400)
        self.assertEqual(converted, [5])


class OldPageTests(unittest.TestCase):
    """N-456: the mission right after a colony left was refused for the token of the page alone."""
    OLD, SENT = {"success": False, "time_remaining": 0, "message": "TXT_ERROR_WRONG_REQUEST_ID"}, {"success": True, "time_remaining": 1800, "message": ""}

    def start(self, answers, away=0):
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log, runner.is_network_error = (lambda *a: None), (lambda exc: isinstance(exc, OSError))
        done, answers = [], iter(answers)

        def state(city_id):
            done.append("read")
            if isinstance(away, Exception):
                raise away
            return {"time_remaining": away}

        client = types.SimpleNamespace(start_piracy_mission=lambda *a, **k: done.append("go") or next(answers), get_piracy_state=state)
        return runner._start_mission("j", client, "101", 7, "ga"), done

    def test_it_is_asked_once_more_with_the_page_read_again(self):
        self.assertEqual(self.start([self.OLD, self.SENT]), (self.SENT, ["go", "read", "go"]))
        self.assertEqual(self.start([self.OLD, self.OLD]), (self.OLD, ["go", "read", "go"]))       # and never a third time

    def test_nothing_else_is_asked_again(self):
        other = {"success": False, "message": "outro motivo"}
        for first in (self.SENT, other):
            self.assertEqual(self.start([first]), (first, ["go"]))

    def test_a_ship_that_is_out_is_not_sent_again(self):
        self.assertEqual(self.start([self.OLD], away=900), ({"success": True, "time_remaining": 900, "message": ""}, ["go", "read"]))
        self.assertEqual(self.start([self.OLD], away=ValueError("x")), (self.OLD, ["go", "read"]))
        self.assertRaises(OSError, self.start, [self.OLD], away=OSError("rede"))


class _Game:
    """The part of the game the special cycle touches: towns, islands, the fortress of the colony and the raids."""

    def __init__(self):
        self.towns, self.calls, self.refuse = ["101"], [], ""
        self.fortress = {"level": 0, "going": 0}
        self.islands = {"4495": [{"position": 1, "id": "9200", "owner_id": "700", "type": "city", "actions": {"piracy_raid": 1}},
                                 {"position": 4, "id": "0", "type": "empty"}, {"position": 17, "type": "empty"}]}
        self.eta, self.free = 3600, 40

    def city(self):
        busy = self.fortress["going"]
        return {"position": [{}] * 17 + [{"building": "pirateFortress", "level": self.fortress["level"]} if self.fortress["level"] or busy else {}],
                "underConstruction": 17 if busy else -1, "endUpgradeTime": int(PIRACY_MODULE.time.time()) + busy}

    def fetch_island_by_id(self, island_id):
        return {"cities": self.islands.get(str(island_id), [])}

    def fetch_island_by_city_id(self, city_id):
        return {"cities": next((i for i in self.islands.values() if any(str(c.get("id")) == str(city_id) for c in i)), [])}

    def get_colonization_preview(self, **kw):
        return {"loading_time_seconds": 60, "travel_time_seconds": self.eta, "transporters": self.free, "capacity_per_transport": 500}

    def __getattr__(self, name):
        def call(*args, **kw):
            self.calls.append((name, args, kw))
            if self.refuse:
                raise RuntimeError(self.refuse)
            if name == "start_colonization":
                self.islands["4495"][1].update(id="555", type="city")
                self.towns.append("555")
            if name in ("build", "upgrade"):
                self.fortress["going"] = 600
            if name == "abandon_colony":
                self.towns.remove(str(args[0]))
            if name == "start_piracy_raid":
                return {"ok": True, "time_remaining": 600, **kw}
            return {}
        return call

    def did(self, name):
        return [c for c in self.calls if c[0] == name]


class FortressUnreadTests(unittest.TestCase):
    """N-467 (Guepardo, 01/01): the fortress answered without its numbers a minute after the manual control."""

    def read(self, *answers):
        runner, done, answers = PiracyMissionRunner.__new__(PiracyMissionRunner), [], iter(answers)
        runner.log = lambda jid, level, text: done.append(text)
        runner._open_city = lambda jid, client, city: done.append("open") or True
        runner._fortress = lambda client, town: (20, 0)

        def state(city_id):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return (lambda: runner._fortress_state("j", types.SimpleNamespace(get_piracy_state=state), "101")), done

    def test_it_is_read_once_more_with_the_city_open_again(self):
        unread = PIRACY_MODULE.FortressUnread("abriu a tela city")
        go, done = self.read(unread, {"capture_points": 5})
        self.assertEqual(go(), {"capture_points": 5})
        self.assertEqual(done, ["A tela da fortaleza veio sem os dados; abrindo a cidade de novo (abriu a tela city)", "open"])
        go, done = self.read({"capture_points": 5})
        self.assertEqual((go(), done), ({"capture_points": 5}, []))
        self.assertRaises(PIRACY_MODULE.FortressUnread, self.read(unread, unread)[0])

    def moved(self, fortresses, hub=None, towns=("101", "202", "303", "555")):
        """fortresses: {town: (level, seconds left)} as the city pages show them now."""
        runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        self.logs, self.told, self.looked = [], [], []
        runner.log = lambda jid, level, text: self.logs.append((level, text))
        answer = {"ok": True, "temporary": ["555"], "likely": ["303"]} if hub is None else hub
        runner.hub = types.SimpleNamespace(piracy_report=lambda ga, job, data: self.told.append(data) or answer)
        runner._fortress = lambda client, town: self.looked.append(town) or fortresses.get(town, (0, 0))
        runner._open_city = lambda *a: True
        runner.resolve_credentials = lambda *a, **k: {"x": 1}
        runner.save_game_client = lambda *a, **k: None

        def unread(city_id):
            raise PIRACY_MODULE.FortressUnread("abriu a tela city")
        runner.get_or_login_game_client = lambda *a, **k: types.SimpleNamespace(get_piracy_state=unread)
        self.addCleanup(setattr, PIRACY_MODULE, "fetch_owned_cities", PIRACY_MODULE.fetch_owned_cities)
        PIRACY_MODULE.fetch_owned_cities = lambda client: [{"id": t, "name": f"C{t}"} for t in towns]
        return lambda **inputs: runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": {"city_id": "101", **inputs}})

    def test_the_job_goes_after_the_fortress_built_in_another_city(self):
        """It was demolished in Duma and built in another city; the small one of a raid colony (555) is never taken for it."""
        out = self.moved({"202": (3, 0), "555": (2, 0)})()
        self.assertEqual((out.success, out.reschedule_seconds, out.reschedule_inputs["city_id"]), (True, 30, "202"))
        self.assertEqual(self.looked, ["101", "303", "202"])                         # the likely one first
        self.assertEqual([(t["what"], t["city_id"]) for t in self.told], [("fortress_lost", "101"), ("fortress_at", "202")])
        self.assertFalse([t for level, t in self.logs if level in ("warn", "error")])

    def test_it_waits_for_the_one_still_being_built(self):
        out = self.moved({"303": (0, 600)})()
        self.assertEqual((out.success, out.reschedule_seconds, out.reschedule_inputs["city_id"]), (True, 660, "303"))
        out = self.moved({"101": (0, 600)})()                                        # demolished and built again in the same city
        self.assertEqual((out.reschedule_seconds, out.reschedule_inputs["city_id"], self.told), (660, "101", []))

    def test_without_any_fortress_it_waits_and_tells_once(self):
        go = self.moved({"555": (2, 0)})
        out = go()
        self.assertEqual((out.success, out.reschedule_seconds, out.reschedule_inputs), (True, 3600, {"fortress_missing": True}))
        self.assertEqual([t["what"] for t in self.told], ["fortress_lost", "fortress_at"])
        self.told.clear()
        go(fortress_missing=True)
        self.assertEqual([t["what"] for t in self.told], ["fortress_lost"])

    def test_nothing_changes_when_it_cannot_be_known(self):
        for case in ({"hub": {"ok": False}}, {"towns": ()}):
            out = self.moved({"202": (3, 0)}, **case)()
            self.assertEqual((out.reschedule_seconds, out.reschedule_inputs), (300, {"fortress_unread": 1}))

    def test_it_waits_and_only_an_answer_that_goes_on_is_an_error(self):
        runner, logs = PiracyMissionRunner.__new__(PiracyMissionRunner), []
        runner.log = lambda jid, level, text: logs.append((level, text))
        runner.resolve_credentials = lambda *a, **k: {"x": 1}
        runner.get_or_login_game_client = lambda *a, **k: object()
        runner.save_game_client = lambda *a, **k: None

        def unread(*a):
            raise PIRACY_MODULE.FortressUnread("resposta vazia")
        runner._fortress_state = unread
        run = lambda times: runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": {"city_id": "101", "fortress_unread": times}})
        first, last = run(0), run(2)
        self.assertEqual((first.success, first.reschedule_seconds, first.reschedule_inputs), (True, 300, {"fortress_unread": 1}))
        self.assertEqual((last.success, last.reschedule_seconds, last.reschedule_inputs), (False, 600, {"fortress_unread": 3}))
        self.assertEqual([level for level, _ in logs if level != "info"], ["warn", "error"])


class SpecialCycleTests(unittest.TestCase):
    """N-441: the hub decides, the runner checks the game before each order and tells what it did."""

    ORDER = {"do": "found", "avatar_id": "700", "player_name": "Tebas", "points": 29000, "target_city_id": "9200", "target_island_id": "4495",
             "spots": [{"island_id": "1", "x": 1, "y": 1, "level": 2}, {"island_id": "4495", "x": 10, "y": 10, "level": 1}], "travel_hours": 12}
    COLONY = {"colony_id": "c1", "town_id": "555", "island_id": "4495", "position": 4, "known_towns": ["101"], "player_name": "Tebas"}

    def setUp(self):
        self.game, self.told, self.logs = _Game(), [], []
        runner = self.runner = PiracyMissionRunner.__new__(PiracyMissionRunner)
        runner.log = lambda jid, level, text: self.logs.append((level, text))
        runner.is_network_error = lambda exc: False
        runner.ships_held = lambda jid, ga, free=None, for_colony=False: 0
        self.opened = []
        runner._open_city = lambda jid, client, city: self.opened.append(city) or True
        self.kept = []
        runner.hub = types.SimpleNamespace(piracy_report=self.report, refresh_island=lambda ga, island: self.kept.append((ga, island)))
        for name, fake in (("fetch_owned_cities", lambda client: [{"id": t} for t in client.towns]),
                           ("fetch_city_payload", lambda client, town: client.city())):
            self.addCleanup(setattr, PIRACY_MODULE, name, getattr(PIRACY_MODULE, name))
            setattr(PIRACY_MODULE, name, fake)

    def report(self, ga, job, data):
        self.told.append(data)
        return {"ok": True, "colony_id": "c1"}

    def order(self, **order):
        return self.runner._colony_order("j", self.game, "ga", "101", order)

    def test_founds_only_after_the_hub_has_the_towns_that_were_there(self):
        self.assertTrue(self.order(**self.ORDER))
        self.assertEqual({k: self.told[0][k] for k in ("what", "known_towns", "position", "island_id", "level", "seconds")},
                         {"what": "founding", "known_towns": ["101"], "position": 4, "island_id": "4495", "level": 1, "seconds": 3660})
        self.assertEqual(self.game.did("start_colonization")[0][2]["resources"], {"wood": 700, "marble": 400})
        self.game = _Game()
        self.runner.hub.piracy_report = lambda *a: (_ for _ in ()).throw(RuntimeError("hub fora"))
        self.assertFalse(self.order(**self.ORDER))
        self.assertEqual(self.game.did("start_colonization"), [])

    def test_what_stops_a_founding_is_told(self):
        slot = self.game.islands["4495"][0]
        for change, undo, why in (
                (lambda: slot.update(state="vacation"), lambda: slot.pop("state"), "férias"),
                (lambda: slot.update(owner_id="9"), lambda: slot.update(owner_id="700"), "dono"),
                (lambda: setattr(self.game, "eta", 50 * 3600), lambda: setattr(self.game, "eta", 3600), "viagem"),
                (lambda: setattr(self.game, "free", 4), lambda: setattr(self.game, "free", 40), "barcos"),
                (lambda: self.game.islands["4495"][1].update(type="city"), lambda: self.game.islands["4495"][1].update(type="empty"), "vaga")):
            change()
            # what is wrong with one player: the hub is asked at once for another; ships are waited for
            self.assertEqual(self.order(**self.ORDER), why != "barcos")
            self.assertEqual(self.told[-1]["what"], "not_founded")
            self.assertEqual((self.told[-1]["scope"], self.told[-1].get("ships")), ("wait", 6) if why == "barcos" else ("target", None))
            self.assertIn(why, self.told[-1]["message"])
            undo()
        self.assertTrue(self.order(**{**self.ORDER, "before": 1}))
        self.assertIn("rodada", self.told[-1]["message"])
        self.assertEqual(self.game.calls, [])

    def city_of(self, citizens, wood, luxury=None, ships=40):
        """The town the settlers leave from: the colony screen only opens with 40 free citizens."""
        class Place:
            def __init__(self):
                self.jobs, self.free, self.sets = {"resource": wood, "tradegood": luxury}, citizens, []

            def read(self, resource):
                return None if self.jobs[resource] is None else {"current_workers": self.jobs[resource], "max_workers": 500, "citizens": self.free}

            def set(self, resource, workers):
                self.free += self.jobs[resource] - workers
                self.sets.append((resource, workers))
                self.jobs[resource] = workers

        place, normal = Place(), self.game.get_colonization_preview

        def preview(**kw):
            if place.free < 40 or not ships:
                refusal = RuntimeError("O jogo não abriu a colonização")
                refusal.citizens, refusal.free_ships = place.free, ships
                raise refusal
            return normal(**kw)

        self.game.get_colonization_preview = preview
        self.runner._workers = lambda client, city_id: place
        return place

    def test_the_workers_complete_the_citizens_and_only_what_is_lacking(self):
        place = self.city_of(citizens=15, wood=300, luxury=200)
        self.assertTrue(self.order(**self.ORDER))
        self.assertEqual([t["what"] for t in self.told], ["borrow", "founding"])          # the hub knows before anyone leaves
        self.assertEqual(self.told[0]["items"], [{"resource": "resource", "before": 300, "taken": 25}])
        self.assertEqual((place.sets, len(self.game.did("start_colonization"))), ([("resource", 275)], 1))
        self.game, self.told = _Game(), []
        place = self.city_of(citizens=0, wood=10, luxury=200)
        self.assertTrue(self.order(**self.ORDER))
        self.assertEqual(place.sets, [("resource", 0), ("tradegood", 170)])

    def test_nobody_is_taken_for_nothing(self):
        place = self.city_of(citizens=0, wood=10)
        self.assertFalse(self.order(**self.ORDER))                              # there are not enough: waits
        self.assertEqual((place.sets, self.told[-1]["scope"], [t["what"] for t in self.told]), ([], "wait", ["not_founded"]))
        place = self.city_of(citizens=0, wood=300, ships=0)
        self.assertFalse(self.order(**self.ORDER))                              # without ships nobody leaves the work
        self.assertEqual((place.sets, self.told[-1]["ships"]), ([], 6))
        place = self.city_of(citizens=0, wood=300)
        self.runner.hub.piracy_report = lambda *a: (_ for _ in ()).throw(RuntimeError("hub fora"))
        self.assertFalse(self.order(**self.ORDER))
        self.assertEqual((place.sets, self.game.did("start_colonization")), ([], []))

    SOURCES = [{"city_id": "202", "name": "Adeus", "x": 9, "y": 10}, {"city_id": "303", "name": "Adiós", "x": 20, "y": 10},
               {"city_id": "101", "name": "Addio", "x": 60, "y": 60}]

    def stocks(self, **by_town):
        """What each town has; the colony screen of a town without 40 citizens does not open."""
        full, normal = {"wood": 9000, "marble": 9000, "gold": 50000}, self.game.get_colonization_preview

        def preview(source_city_id, **kw):
            self.asked.append(source_city_id)
            have = {**full, **by_town.get("t" + source_city_id, {})}
            citizens = have.pop("citizens", 100)
            if citizens < 40:
                refusal = RuntimeError("O jogo não abriu a colonização")
                refusal.citizens, refusal.free_ships, refusal.stock = citizens, 40, have
                raise refusal
            return {**normal(source_city_id=source_city_id, **kw), "stock": have}

        self.asked, self.opened[:] = [], []
        self.game.get_colonization_preview = preview
        return preview

    def test_the_settlers_leave_from_the_nearest_town_that_has_it_all(self):
        """N-468 (Carcereiro, 01/01): the town of the fortress had 1.316 of wood, and the others had plenty."""
        order = {**self.ORDER, "sources": self.SOURCES[::-1]}
        self.stocks()
        state = {}
        self.assertTrue(self.runner._colony_order("j", self.game, "ga", "101", order, state))
        self.assertEqual((self.asked, self.opened, state), (["202"], ["202", "101"], {"_hunt_home": ""}))
        self.assertEqual(self.game.did("start_colonization")[0][2]["source_city_id"], "202")
        self.assertIn("saindo de Adeus", self.logs[-1][1])
        self.game, self.told = _Game(), []
        self.stocks(t202={"marble": 399})
        self.assertTrue(self.order(**order))
        self.assertEqual((self.asked, self.game.did("start_colonization")[0][2]["source_city_id"]), (["202", "303"], "303"))
        self.assertIn(("info", "Adeus não serve para fundar: tem 399 de 400 de mármore"), self.logs)
        self.assertEqual([t["what"] for t in self.told], ["founding"])

    def test_nobody_leaves_the_work_for_a_town_without_the_goods(self):
        place = self.city_of(citizens=0, wood=300)
        self.stocks(t101={"citizens": 0, "wood": 1316})
        self.assertFalse(self.order(**self.ORDER))
        self.assertEqual((place.sets, [t["what"] for t in self.told], self.told[-1]["scope"]), ([], ["not_founded"], "wait"))
        self.assertEqual(self.told[-1]["message"], "a cidade tem 1.316 de 1.950 de madeira")
        self.game, few = _Game(), {"wood": 10}
        self.stocks(t101=few, t202=few, t303=few)
        self.assertFalse(self.order(**self.ORDER, sources=self.SOURCES))
        self.assertEqual(self.told[-1]["message"], "nenhuma cidade pode mandar agora; Adeus, a mais perto, tem 10 de 1.950 de madeira")
        self.assertEqual((self.asked, self.opened[-1], self.game.did("start_colonization")), (["202", "303", "101"], "101", []))
        self.game = _Game()
        self.stocks(t202={"gold": 100})
        self.assertFalse(self.order(**self.ORDER, sources=self.SOURCES))
        self.assertEqual((self.asked, self.told[-1]["message"]), (["202"], "a conta tem 100 de 9.000 de ouro"))

    def test_the_town_of_the_fortress_that_does_not_open_again_is_kept_for_later(self):
        self.stocks()
        state = {}
        self.runner._open_city = lambda jid, client, city: city != "101"
        self.assertTrue(self.runner._colony_order("j", self.game, "ga", "101", {**self.ORDER, "sources": self.SOURCES}, state))
        self.assertEqual(state, {"_hunt_home": "101"})

    def test_the_workers_go_back_as_the_citizens_do(self):
        def back(place, taken=25, before=300):
            self.runner._workers = lambda client, city_id: place
            self.assertFalse(self.order(do="workers", colony_id="c1", city_id="101", items=[{"resource": "resource", "before": before, "taken": taken}]))
            return place.sets, self.told[-1]["items"]

        left = lambda n: [{"resource": "resource", "before": 300, "taken": n}]
        self.assertEqual(back(self.city_of(citizens=0, wood=275)), ([], left(25)))
        self.assertEqual(back(self.city_of(citizens=10, wood=275)), ([("resource", 285)], left(15)))
        self.assertEqual(back(self.city_of(citizens=90, wood=275)), ([("resource", 300)], []))
        self.assertEqual(back(self.city_of(citizens=90, wood=300)), ([], []))              # another job already put them back
        self.assertEqual(back(self.city_of(citizens=90, wood=100)), ([("resource", 125)], []))      # lowered by hand: only what was taken

    def test_the_colony_is_the_town_in_that_place_and_no_other(self):
        look = {"do": "look", **self.COLONY}
        self.game.towns.append("777")                          # a colony of mine founded elsewhere meanwhile
        self.assertFalse(self.order(**look))
        self.game.islands["4495"][1].update(id="888", type="city")          # somebody else took the place
        self.assertFalse(self.order(**look))
        self.assertEqual(self.told, [])
        self.game.islands["4495"][1].update(id="555")
        self.game.towns.append("555")
        self.assertTrue(self.order(**look))
        self.assertEqual(self.told, [{"what": "founded", "colony_id": "c1", "town_id": "555"}])

    def test_the_fortress_goes_up_level_by_level(self):
        order = {"do": "fortress", "level": 2, **self.COLONY}
        self.order(**order)
        self.assertEqual((self.told[-1]["level"], self.told[-1]["seconds"] > 590, len(self.game.did("build"))), (0, True, 1))
        self.game.fortress.update(level=1, going=0)
        self.order(**order)
        self.assertEqual((self.told[-1]["level"], self.told[-1]["seconds"] > 590, len(self.game.did("upgrade"))), (1, True, 1))
        self.game.fortress.update(level=2, going=0)
        self.order(**order)
        self.assertEqual((self.told[-1]["level"], self.told[-1]["seconds"], len(self.game.did("upgrade"))), (2, 0, 1))
        self.game.fortress.update(level=1)
        self.game.refuse = "falta madeira"
        self.order(**order)
        self.assertEqual(self.told[-1]["message"], "falta madeira")

    # ── N-470: above the level that the settlers pay for ──

    CLIMB = {"do": "fortress", "level": 4, **COLONY, "avatar_id": "700", "target_city_id": "9200", "target_island_id": "4495",
             "costs": {"3": {"wood": 1817, "marble": 1017}, "4": {"wood": 2737, "marble": 1570}},
             "sources": [{"city_id": "102", "name": "Perto"}, {"city_id": "101", "name": "Casa"}]}

    def climbing(self, level=2, stock=(470, 180), store=0, coming=(), ships=40, trip=7200, shown=None, towns=None, kept=None):
        """The colony at that level, the stock of each town and the fleets; what leaves is in self.sent."""
        kinds = ("wood", "marble")
        self.game = _Game()
        self.game.fortress.update(level=level)
        places = self.game.city()["position"]
        places[3] = {"building": "buildingGround land", "level": 0}
        if store:
            places[3] = {"building": "warehouse", "level": store}
        self.works = {"position": places, "underConstruction": -1, "lockedPosition": {"2": "research"}}
        self.game.city = lambda: self.works
        caps = PIRACY_MODULE.STORE[store]
        have = {"555": stock, "102": (90000, 90000), "101": (90000, 90000), **(towns or {})}
        goods = lambda town: types.SimpleNamespace(available_resources=dict(zip(kinds, have[str(town)])),
                                                   free_space={k: (caps if str(town) == "555" else 10 ** 6) - n for k, n in zip(kinds, have[str(town)])})
        runner, self.sent, self.told, self.homes = self.runner, [], [], []
        runner._city_goods = lambda client, town: goods(town)
        runner._on_the_way = lambda client, town: list(coming)
        runner._shown_cost = lambda client, town: shown or {"wood": 1562, "marble": 874}
        runner._back_home = lambda jid, client, city, inputs: self.homes.append(city)
        runner.hub.get_construction_reservations = lambda **kw: {"reservations": kept or {}}

        def prepare(client, *, from_city_id, to_city_id, requested, held_ships):
            free, room = ships - held_ships(ships), goods("555").free_space
            left, out = free * 500, {}
            for k in kinds:
                out[k] = min(requested[k], room[k], left)
                left -= out[k]
            return types.SimpleNamespace(eta={"total_seconds": trip}, dispatched=out, total_dispatched=sum(out.values()), effective_ship_capacity=500,
                                         origin=from_city_id)

        transport = types.ModuleType("services.resource_transport")
        transport.prepare_transport = prepare
        transport.submit_transport = lambda client, plan: self.sent.append((plan.origin, plan.dispatched)) or {"ok": True}
        fakes = unittest.mock.patch.dict(sys.modules, {"services": types.ModuleType("services"), "services.resource_transport": transport})
        fakes.start()
        self.addCleanup(fakes.stop)

    def test_the_first_levels_are_as_before(self):
        self.climbing(level=1)
        self.game.city = _Game.city.__get__(self.game)
        self.order(**self.CLIMB)
        self.assertEqual((len(self.game.did("upgrade")), self.sent, self.told[-1]["level"]), (1, [], 1))

    def test_the_warehouse_comes_before_the_goods_that_do_not_fit(self):
        self.climbing()
        self.game.build = lambda **kw: (self.game.calls.append(("build", (), kw)), self.works.update(underConstruction=3, endUpgradeTime=int(PIRACY_MODULE.time.time()) + 60))
        self.order(**self.CLIMB)
        self.assertEqual([(c[2]["building_type"], c[2]["position"]) for c in self.game.did("build")], [("warehouse", 3)])
        self.assertEqual((self.sent, 50 < self.told[-1]["seconds"] <= 60), ([], True))

    def test_everything_goes_at_once_from_the_nearest_town(self):
        self.climbing(store=1)
        self.order(**self.CLIMB)
        rest = (PIRACY_MODULE.math.ceil(2737 * (1562 / 1817) * 1.02), PIRACY_MODULE.math.ceil(1570 * (874 / 1017) * 1.02))
        self.assertEqual(self.sent, [("102", {"wood": 1562 + rest[0] - 470, "marble": 874 + rest[1] - 180})])
        told = self.told[-1]
        self.assertEqual((told["level"], told["seconds"], told["supply"]["seconds"], "give_up" in told, self.homes), (2, 7260, 7200, False, ["101"]))

    def test_what_is_on_its_way_is_not_sent_again(self):
        self.climbing(store=1, coming=[(3000, {"wood": 4000, "marble": 2300})])
        self.order(**self.CLIMB)
        self.assertEqual((self.sent, self.told[-1]["seconds"]), ([], 3060))
        self.climbing(store=1)                                                          # the list of fleets did not open
        self.order(**{**self.CLIMB, "supply_until": int(PIRACY_MODULE.time.time()) + 3000})
        self.assertEqual((self.sent, 3050 <= self.told[-1]["seconds"] <= 3060), ([], True))

    def test_with_the_goods_there_the_fortress_goes_up(self):
        self.climbing(store=1, stock=(4000, 2300))
        self.order(**self.CLIMB)
        self.assertEqual((len(self.game.did("upgrade")), self.sent), (1, []))

    def test_what_the_works_hold_stays_and_the_next_town_completes_it(self):
        self.climbing(store=1, towns={"102": (3000, 90000)}, kept={"102": {"wood": 2000}})
        self.order(**self.CLIMB)
        self.assertEqual([(city, goods["wood"]) for city, goods in self.sent][0], ("102", 1000))
        self.assertEqual(self.sent[1][0], "101")
        self.climbing(store=1, towns={"102": (10, 10), "101": (10, 10)})
        self.order(**self.CLIMB)
        self.assertEqual((self.sent, self.told[-1]["waiting"]), ([], True))
        self.runner.hub.get_construction_reservations = lambda **kw: (_ for _ in ()).throw(RuntimeError("fora"))
        self.order(**self.CLIMB)
        self.assertEqual((self.sent, self.told[-1]["waiting"]), ([], True))

    def test_without_ships_it_waits_and_they_are_kept(self):
        self.climbing(store=1, ships=2)
        self.order(**self.CLIMB)
        self.assertEqual((self.sent, self.told[-1]["ships"] > 9, self.told[-1]["waiting"]), ([], True, True))

    def test_nothing_is_spent_when_the_fortress_is_gone_or_it_is_late(self):
        self.climbing(store=1)
        self.game.islands["4495"][0]["actions"] = []
        self.order(**self.CLIMB)
        self.assertEqual((self.sent, self.told[-1]["gone"], self.told[-1]["give_up"]), ([], True, True))
        self.climbing(store=1)
        self.order(**{**self.CLIMB, "before": int(PIRACY_MODULE.time.time()) + 3600})
        self.assertEqual((self.sent, self.told[-1]["give_up"]), ([], True))

    def test_the_colony_gets_the_name_chosen_for_its_target(self):
        names = {"555": "Polis"}
        self.game.rename_city = lambda town, name: names.update({str(town): name})
        self.game.city = lambda: {"name": names["555"].replace("'", "&#39;")}
        order = {"do": "name", "name": "D'Avisei", **self.COLONY}
        self.assertTrue(self.order(**order))
        self.assertEqual((names["555"], self.told[-1]["what"], self.told[-1]["done"]), ("D'Avisei", "named", True))
        self.assertEqual(self.opened, ["555", "101"])                          # and back to the town of the missions
        self.game.rename_city = lambda town, name: None
        self.assertTrue(self.order(**{**order, "name": "Outro"}))
        self.assertFalse(self.told[-1]["done"])
        self.told.clear()
        for wrong in ({"town_id": "101"}, {"known_towns": []}, {"name": ""}, {"known_towns": ["555"]}):
            self.assertFalse(self.order(**{**order, **wrong}))
        self.assertEqual(self.told, [])

    def test_a_raid_on_a_town_of_the_map_needs_the_mark(self):
        self.game.islands["4495"][0]["actions"] = []
        raid = {**self.RAID, "check_mark": True}
        state = {"capture_points": 20000, "complete_crew_points": 2500, "city_id": "101"}
        self.assertEqual(self.runner._hunt_raid("j", self.game, "ga", raid, state, {}), 0)
        self.assertEqual(([t["what"] for t in self.told], self.told[0]["gone"], self.game.did("start_piracy_raid")), (["not_founded"], True, []))

    def test_a_marked_player_is_looked_at_before_the_settlers_leave(self):
        self.game.islands["4495"][0]["actions"] = []
        self.assertTrue(self.order(**{**self.ORDER, "check_mark": True}))
        self.assertEqual((self.told[-1]["what"], self.told[-1]["gone"], self.game.did("start_colonization")), ("not_founded", True, []))
        self.assertTrue(self.order(**self.ORDER))                                       # the others as before
        self.game = _Game()
        self.assertTrue(self.order(**{**self.ORDER, "check_mark": True, "spots": [{"island_id": "4495", "x": 10, "y": 10, "level": 4}]}))
        self.assertEqual((self.told[-1]["level"], self.game.did("start_colonization")[0][2]["resources"]), (4, {"wood": 1800, "marble": 1000}))

    def test_the_piracy_job_only_tells_when_the_colony_is_gone(self):
        self.game.islands["4495"][1].update(id="555", type="city")
        self.game.towns = ["101", "555"]
        leave = {"do": "leave", **self.COLONY}
        for wrong in ({"town_id": "101"}, {"known_towns": []}, {"known_towns": ["555"]}, {"town_id": ""}, {"position": 9}, {"town_id": "0"}):
            self.assertFalse(self.order(**{**leave, **wrong}), wrong)
        self.assertEqual((self.game.did("abandon_colony"), self.told), ([], []))
        self.assertFalse(self.order(**leave))                  # still there: the job "Abandonar Colônia" sees to it
        self.assertEqual((self.game.did("abandon_colony"), self.told), ([], []))
        self.game.towns = ["101"]
        self.assertTrue(self.order(**leave))
        self.assertEqual(self.told[-1]["what"], "gone")

    def test_the_fortress_of_a_colony_to_be_left_is_taken_down_and_never_another_one(self):
        """N-481: nobody raids the account through a town that only waits to be abandoned."""
        self.game.islands["4495"][1].update(id="555", type="city")
        self.game.towns, self.game.fortress["level"] = ["101", "555"], 2
        done = []

        def one_level(town, position, level):
            done.append((town, position, level))
            self.game.fortress["level"] -= 1
            return []

        self.game.one_level = one_level
        raze = {"do": "raze", "level": 2, **self.COLONY}
        for wrong in ({"town_id": "101"}, {"known_towns": []}, {"known_towns": ["555"]}, {"town_id": ""}, {"position": 9}, {"town_id": "0"}):
            self.assertFalse(self.order(**{**raze, **wrong}), wrong)
        self.assertEqual((done, self.told), ([], []))
        self.game.fortress["going"] = 300                      # in works: the next cycle sees to it
        self.assertFalse(self.order(**raze))
        self.assertEqual((done, self.told), ([], []))
        self.game.fortress["going"], self.opened[:] = 0, []
        self.assertTrue(self.order(**raze))
        self.assertEqual((done, self.opened), ([("555", 17, 2), ("555", 17, 1)], ["555", "101"]))
        self.assertEqual({k: self.told[-1][k] for k in ("what", "colony_id", "level")}, {"what": "razed", "colony_id": "c1", "level": 0})
        self.game.fortress["level"] = 2
        self.game.one_level = lambda *a: [{"text": "Há um assalto a caminho"}]
        told = len(self.told)
        self.assertFalse(self.order(**raze))
        self.assertEqual(len(self.told), told)
        self.assertIn("Há um assalto a caminho", self.logs[-1][1])

    RAID = {"source_city_id": "555", "target_city_id": "9200", "target_island_id": "4495", "avatar_id": "700", "player_name": "Tebas",
            "points": 29000, "distance": 0.0, "reason": "vem juntando", "colony_id": "c1", "list_at": "2026-12-20T17:00:00+00:00"}

    def raid(self, sink=None, source="555"):
        return self.runner._hunt_raid("j", self.game, "ga", {**self.RAID, "source_city_id": source},
                                      {"capture_points": 20000, "complete_crew_points": 2500, "city_id": "101"},
                                      {} if sink is None else sink)

    def test_the_raid_is_checked_sent_and_told(self):
        sink = {"_hunt_convert_points": 500}
        self.assertEqual(self.raid(sink), 600)                                 # the game counts the way there: back when it lands
        self.assertEqual({k: self.told[0][k] for k in ("what", "sent", "seconds", "points_before", "crew", "converting", "code", "avatar_id")},
                         {"what": "raid", "sent": True, "seconds": 1200, "points_before": 20000, "crew": 2500, "converting": 500, "code": 1,
                          "avatar_id": "700"})
        self.assertEqual(self.told[0]["legs"], 2)
        self.assertAlmostEqual(sink["_hunt_raid_until"], PIRACY_MODULE.time.time() + 1200, delta=5)
        self.assertEqual((self.opened, sink["_hunt_home"], sink["_hunt_raid_lands"]), (["555", "101"], "", 0))

    def test_the_raid_only_leaves_with_its_city_open(self):
        """N-445: the first raid of a colony left from the town, three hours away instead of twenty minutes."""
        steps = []
        self.runner._open_city = lambda jid, client, city: steps.append(city) or city != "555"
        sink = {}
        self.assertEqual((self.raid(sink), self.told, self.game.did("start_piracy_raid")), (0, [], []))
        self.assertEqual((steps, sink["_hunt_home"]), (["555", "101"], ""))    # and the town is open again for the mission
        self.runner._open_city = lambda jid, client, city: city == "555"
        self.assertEqual((self.raid(sink), sink["_hunt_home"]), (600, "101"))  # the town did not open: the next cycle does it first

        def broken(jid, client, city):
            if city == "101":
                raise RuntimeError("rede")
            return True

        self.runner._open_city, self.told, sink = broken, [], {}
        self.assertEqual((self.raid(sink), self.told[0]["sent"], sink["_hunt_home"]), (600, True, "101"))   # told all the same

    def test_a_raid_from_the_town_leaves_the_town_open(self):
        sink = {}
        self.raid(sink, source="101")
        self.assertEqual((self.opened, sink["_hunt_home"]), (["101"], ""))
        self.assertAlmostEqual(sink["_hunt_raid_lands"], PIRACY_MODULE.time.time() + 600, delta=5)
        # after the landing the game says it: a ship that did not come back is not waited for
        _out, _sink, asked = self.step([{}], _hunt_raid_until=2000, _hunt_raid_lands=800)
        self.assertEqual(asked[0]["ship_left"], 0)
        _out, _sink, asked = self.step([{}], _hunt_raid_until=2000, _hunt_raid_lands=950)
        self.assertEqual(asked[0]["ship_left"], 1000)

    def test_a_raid_that_does_not_leave_is_told_and_the_missions_go_on(self):
        self.game.islands["4495"][0]["state"] = "umod"
        self.assertEqual(self.raid(), 0)
        self.assertEqual((self.told[-1]["sent"], self.told[-1]["message"], self.game.calls), (False, "entrou em férias", []))
        self.game.islands["4495"][0].pop("state")
        self.runner.interaction_gate = lambda *a, **k: {"permanent": True}
        self.assertEqual((self.raid(), self.told[-1]["message"]), (0, "amigo, aliado ou conta ligada"))
        self.runner.interaction_gate = lambda *a, **k: {"permanent": False}
        before = len(self.told)
        self.assertEqual((self.raid(), len(self.told)), (0, before))           # another character is on it: later
        self.runner.interaction_gate = lambda *a, **k: None
        self.runner._direct_raid = lambda *a: None
        self.game.islands["4495"][0]["actions"] = {"piracy_raid": 6}
        self.assertEqual((self.raid(), self.told[-1]["message"], self.told[-1]["code"]), (0, "fora do alcance da fortaleza", 6))

    def test_the_hub_hears_of_the_island_before_it_is_asked_about_the_player(self):
        """N-455: who joined an alliance after the map was read is protected all the same, from a raid and from a colony."""
        asked = []
        self.runner.interaction_gate = lambda jid, ga, **kw: asked.append((len(self.kept), kw)) or {"permanent": True}
        self.assertEqual((self.raid(), self.game.calls, self.kept[0][0]), (0, [], "ga"))
        self.assertEqual(self.kept[0][1]["cities"][0]["id"], "9200")
        self.assertTrue(self.order(**self.ORDER))                              # not this player: the next one may be
        self.assertEqual((self.told[-1]["what"], self.told[-1]["message"]), ("not_founded", "amigo, aliado ou conta ligada"))
        self.assertEqual(asked, [(1, {"city_id": "9200", "attack": True, "allies": True}), (2, {"city_id": "9200", "attack": True, "allies": True})])
        self.assertEqual(self.game.did("start_colonization"), [])

    def step(self, answers, **inputs):
        asked, sink = [], {}
        answers = iter(answers)
        self.runner.hub.piracy_step = lambda ga, job, state: asked.append(state) or next(answers)
        state = {"capture_points": 20000, "complete_crew_points": 2500, "fortress_level": 17, "time_remaining": 0}
        out = self.runner._hunt_step("j", self.game, "ga", "101", state, inputs, sink, None, 1000)
        return out, sink, asked

    def test_the_hub_is_asked_again_after_each_change(self):
        out, sink, asked = self.step([{"orders": [self.ORDER]}, {"orders": [], "wake_at": 99, "place": {"goal": 25, "want": 37000, "state": "climb"}}])
        self.assertEqual((len(asked), out["wake_at"], sink["piracy_place"]["goal"]), (2, 99, 25))
        self.assertIn("25º (37.000 pontos), juntando pontos", self.logs[-1][1])

    def test_the_ship_of_a_colony_and_a_conversion_under_way_are_said(self):
        _out, sink, asked = self.step([{}], _hunt_raid_until=1600, _hunt_convert_points=700, _hunt_convert_until=1500)
        self.assertEqual((asked[0]["ship_left"], asked[0]["converting"], sink["_hunt_convert_points"]), (600, 700, 700))
        _out, sink, asked = self.step([{}], _hunt_raid_until=900, _hunt_convert_points=700, _hunt_convert_until=900)
        self.assertEqual((asked[0]["ship_left"], asked[0]["converting"], sink["_hunt_convert_points"]), (0, 0, 0))

    def test_how_the_raid_ended_is_read_when_it_lands_and_told_once(self):
        told = {"avatar_id": "700", "player_name": "Tebas", "city_id": "9200", "lands": 900, "back": 1500}
        sink, reads = {}, []
        self.raid(sink)
        self.assertEqual({k: sink["_hunt_raid_told"][k] for k in ("avatar_id", "city_id")}, {"avatar_id": "700", "city_id": "9200"})
        self.assertEqual(sink["_hunt_raid_told"]["back"] - sink["_hunt_raid_told"]["lands"], 600)

        def answer(found):
            self.game.get_piracy_raid_result = lambda *a: reads.append(a) or found
        answer({"result": "lost", "points": 0})
        _out, sink, asked = self.step([{}], _hunt_raid_told=told, _hunt_raid_until=1500)
        self.assertEqual((asked[0]["raid"], reads), ({"avatar_id": "700", "result": "lost", "points": 0}, [("101", "9200", "700", 900)]))
        self.assertIsNone(sink["_hunt_raid_told"])
        self.assertIn("Tebas: perdeu", self.logs[-1][1])
        # before it lands nothing is read; with no message it is asked again until the ship is back
        for when, read, kept in (({"lands": 1100}, 0, True), ({}, 1, True), ({"back": 1000}, 1, False)):
            reads.clear()
            answer(None)
            _out, sink, asked = self.step([{}], _hunt_raid_told={**told, **when})
            self.assertEqual((len(reads), "raid" in asked[0], "_hunt_raid_told" not in sink), (read, False, kept), when)
        # the hub did not answer: it is told the next time
        answer({"result": "empty", "points": 0})
        self.runner.hub.piracy_step = lambda *a: (_ for _ in ()).throw(RuntimeError("404"))
        sink = {}
        self.runner._hunt_step("j", self.game, "ga", "101", {}, {"_hunt_raid_told": told}, sink, None, 1000)
        self.assertNotIn("_hunt_raid_told", sink)

    def test_without_the_hub_nothing_is_ordered(self):
        self.runner.hub.piracy_step = lambda *a: (_ for _ in ()).throw(RuntimeError("404"))
        out = self.runner._hunt_step("j", self.game, "ga", "101", {}, {}, {}, None, 1000)
        self.assertEqual((out["unreachable"], self.logs), (True, []))          # both off: not even a warning

    def test_a_lot_at_a_time(self):
        state = {"conversion_factor": 10, "conversion_time_base": 156, "conversion_time_per_unit": 7, "fortress_level": 17}
        asked = []
        self.runner._convert_checked = lambda jid, client, city, crew, *a: asked.append(crew) or crew
        sink = {"total_crew_converted": 5}
        self.assertEqual(self.runner._convert_some("j", self.game, "1", 40000, 60000, state, 1000, 7, sink), 234)
        self.assertEqual((sink["_hunt_convert_points"], sink["_hunt_convert_until"], sink["total_crew_converted"]), (2340, 1000 + 156 + 1638, 239))
        self.assertEqual(self.runner._convert_some("j", self.game, "1", 40000, 60000, state, 1000, 7, sink), 0)     # one at a time
        self.assertEqual(self.runner._convert_some("j", self.game, "1", 40000, 60000, state, 1000, 13, {}), (14400 - 156) // 7)
        self.assertEqual(self.runner._convert_some("j", self.game, "1", 500, 60000, state, 1000, 7, {}), 50)

    def test_the_final_share_is_taken_once_and_of_what_comes_after(self):
        inputs, sink = {"final_phase_convert_percent": 50}, {}
        self.assertEqual(self.runner._final_convert(inputs, 40000, 7200, 1000, sink), 20000)
        after = {**inputs, **sink, "_final_left": 0, "last_capture_points": 20000, "last_time_remaining": 1800}
        self.assertEqual(self.runner._final_convert(after, 20700, 5400, 2800, {}), 350)
        ended = {**after, "_final_left": 100, "_hunt_convert_points": 2500, "_hunt_convert_until": 2000}
        self.assertEqual(self.runner._final_convert(ended, 18200, 5400, 2800, {}), 450)
        self.assertEqual(self.runner._final_convert({}, 40000, 7200, 1000, {}), 0)            # nothing chosen: all are kept

    def test_back_earlier_when_a_colony_needs_it(self):
        now = int(PIRACY_MODULE.time.time())
        self.assertEqual(self.runner._until(5000, {}), 5000)
        self.assertAlmostEqual(self.runner._until(5000, {"wake_at": now + 600}), 630, delta=2)
        self.assertEqual(self.runner._until(5000, {"wake_at": now - 50}), 60)
        self.assertEqual(self.runner._until(300, {"wake_at": now + 600}), 300)
