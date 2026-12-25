"""N-427: the plan reads only the cost of the work, and a city does not stand still for days waiting for a resource."""
import time
import types as pytypes
import unittest
from datetime import datetime, timezone

from runners import city as CITY

Runner = CITY.ConstructionPlanRunner
HOUR = 3600


def sidebar(costs, took="1h 8m", level=5):
    rows = "\n".join(f'<li class="{k} "\n title="x: {v}"><span class="accesshint">x: </span>{v}</li>' for k, v in costs)
    return (f'<div id="buildingUpgrade" class="dynamic"><h3 class="header">Melhorar </h3><ul class="actions"><li class="upgrade">'
            f'<a id="js_buildingUpgradeButton" class="action_btn " href="?action=UpgradeExistingBuilding">Melhorar</a></li></ul>'
            f'<h4>Necessário para o nível {level}:</h4><ul class="resources ">{rows}<li class="time">'
            f'<span class="accesshint">Tempo de construção: </span>{took} <div class="tooltip"><div>Tempo de construção: 9h 9m 9s</div>'
            f'</div></li></ul></div>')


class CostOfTheWorkTests(unittest.TestCase):
    def test_other_costs_on_the_same_screen_are_not_of_the_work(self):
        others = '<ul class="resources"><li class="wood">122</li><li class="marble">115</li><li class="glass">78</li></ul>'
        page = others + sidebar([("wood", "3.358"), ("marble", "369")]) + others
        self.assertEqual(CITY._parse_live_sidebar_costs(page), {"wood": 3358, "wine": 0, "marble": 369, "glas": 0, "sulfur": 0})

    def test_a_work_that_does_cost_crystal_keeps_it(self):
        self.assertEqual(CITY._parse_live_sidebar_costs(sidebar([("wood", "90"), ("glass", "1.250")]))["glas"], 1250)

    def test_without_the_list_nothing_is_guessed_from_the_rest_of_the_screen(self):
        self.assertFalse(any(CITY._parse_live_sidebar_costs('<ul class="resources"><li class="glass">78</li></ul>').values()))
        self.assertFalse(any(CITY._parse_live_sidebar_costs('<div id="buildingUpgrade"><p>Em obra</p></div>').values()))

    def test_the_time_shown_is_read_and_an_unknown_form_is_not_guessed(self):
        self.assertEqual(CITY._parse_live_sidebar_seconds(sidebar([("wood", "1")])), HOUR + 8 * 60)
        self.assertEqual(CITY._parse_live_sidebar_seconds(sidebar([("wood", "1")], took="2D 3h")), 51 * HOUR)
        self.assertIsNone(CITY._parse_live_sidebar_seconds(sidebar([("wood", "1")], took="1h 5min")))
        self.assertIsNone(CITY._parse_live_sidebar_seconds("<p></p>"))


def step(index, building, position, costs, seconds=HOUR, **extra):
    zero = {"wood": 0, "wine": 0, "marble": 0, "glas": 0, "sulfur": 0}
    return {"index": index, "city_id": "7", "city_name": "Polis", "building_id": building, "building_name": building,
            "building_position": position, "mode": "upgrade", "target_level": 9,
            "level_rows": [{"level": 3, "adjusted_seconds": seconds, "base_seconds": seconds, "costs": {**zero, **costs}}], **extra}


class MeanwhileTests(unittest.TestCase):
    """The first step (temple) lacks crystal; the others only use wood and marble."""

    def run_plan(self, steps, arrival=72 * HOUR, stock=None, live_seconds=None, live_costs=None, skip=False):
        stock = stock or {"wood": 10000, "wine": 0, "marble": 10000, "glas": 10, "sulfur": 0}
        city = {"id": "7", "name": "Polis", **{("crystal" if k == "glas" else k): v for k, v in stock.items()},
                "buildings": [{"building": s["building_id"], "level": 2, "position": s["building_position"], "is_upgrading": False}
                              for s in steps]}
        runner = Runner.__new__(Runner)
        logs = []
        runner.hub, runner.sessions, runner._config_cache, runner._config_cache_at = pytypes.SimpleNamespace(), None, None, 0.0
        runner.log = lambda jid, level, msg: logs.append(msg)
        snapshot = {"updated_at": datetime.now(timezone.utc).isoformat(), "cities": [city]}
        runner._get_snapshot = lambda *a: snapshot
        runner._ensure_status_refresh = lambda *a: None
        runner.is_snapshot_stale = lambda snapshot: False
        runner.get_agent_config = lambda: {}
        runner._get_open_construction_support = lambda jid: {}
        runner.resolve_credentials = lambda *a, **k: {}
        runner.save_game_client = lambda *a, **k: None
        runner._prefetch_window_transport = lambda **k: False
        asked = []

        def missing(**kwargs):
            asked.append(kwargs["pending"]["building_id"])
            runner._last_arrival_seconds = arrival
            runner._last_missing_skip_reason = "resource_stall_no_eta" if skip else None
            return 1800, False, None, skip

        runner._handle_missing_resources = missing
        built = []
        client = pytypes.SimpleNamespace(
            _server_url="https://example.invalid/", _action_request="t",
            _request=lambda *a, **k: pytypes.SimpleNamespace(text='actionRequest:"t"', status_code=200),
            upgrade=lambda **k: built.append(k["template_view"]) or {"errors": [], "notifications": []})
        runner._get_client = lambda job: (client, "ga")

        def debug(**kwargs):
            name = kwargs["pending"]["building_id"]
            costs = (live_costs or {}).get(name)
            return {"live_stock": dict(stock), "live_costs": costs, "live_seconds": (live_seconds or {}).get(name),
                    "live_missing": {k: max(0, costs[k] - stock[k]) for k in costs} if costs else None,
                    "button_state": {}, "debug_line": ""}

        runner._collect_live_step_debug = debug
        original, CITY._confirm_building_state = CITY._confirm_building_state, lambda *a, **k: {
            "level": 2, "is_upgrading": True, "construction_end_at": int(time.time()) + 900}
        try:
            result = runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "ga", "inputs": {
                "queue_strategy": "fifo", "construction_plan_steps": steps}})
        finally:
            CITY._confirm_building_state = original
        self.assertTrue(result.success, result.data)
        self.logs, self.asked = logs, asked
        return built

    def test_a_wait_of_days_is_used_by_another_work(self):
        temple, wall = step(1, "temple", 5, {"wood": 100, "glas": 500}), step(2, "wall", 6, {"wood": 200, "marble": 300})
        self.assertEqual(self.run_plan([temple, wall]), ["wall"])
        self.assertTrue(any("Enquanto temple Lv 3 espera recurso, fazendo wall Lv 3" in line for line in self.logs))
        self.assertEqual(self.asked, ["temple"])                    # nothing is sent for the one in the meantime

    def test_a_work_that_ends_after_the_resource_arrives_does_not_start(self):
        temple, wall = step(1, "temple", 5, {"glas": 500}), step(2, "wall", 6, {"wood": 200}, seconds=2 * HOUR)
        self.assertEqual(self.run_plan([temple, wall], arrival=90 * 60), [])
        self.assertEqual(self.run_plan([temple, wall], arrival=5 * HOUR), ["wall"])

    def test_the_time_of_the_game_decides_and_the_next_one_is_tried(self):
        steps = [step(1, "temple", 5, {"glas": 500}), step(2, "wall", 6, {"wood": 200}, seconds=60), step(3, "port", 1, {"wood": 200}, seconds=60)]
        self.assertEqual(self.run_plan(steps, arrival=2 * HOUR, live_seconds={"wall": 3 * HOUR, "port": HOUR}), ["port"])

    def test_what_the_waiting_work_costs_stays_in_stock(self):
        temple, wall = step(1, "temple", 5, {"wood": 9900, "glas": 500}), step(2, "wall", 6, {"wood": 200})
        self.assertEqual(self.run_plan([temple, wall]), [])
        costs = {"wood": 150, "wine": 0, "marble": 0, "glas": 0, "sulfur": 0}
        self.assertEqual(self.run_plan([step(1, "temple", 5, {"wood": 9900, "glas": 500}), step(2, "wall", 6, {"wood": 50})],
                                       live_costs={"wall": costs}), [])

    def test_a_work_put_first_by_the_user_still_holds_the_city(self):
        temple = step(1, "temple", 5, {"glas": 500}, priority_order=1, priority_level=9)
        self.assertEqual(self.run_plan([temple, step(2, "wall", 6, {"wood": 200})]), [])

    def test_the_lack_found_only_in_the_game_also_lets_another_work_go(self):
        temple, wall = step(1, "temple", 5, {"wood": 100}), step(2, "wall", 6, {"wood": 200})
        costs = {"wood": 100, "wine": 0, "marble": 0, "glas": 500, "sulfur": 0}
        self.assertEqual(self.run_plan([temple, wall], live_costs={"temple": costs}), ["wall"])

    def test_two_steps_with_nobody_knowing_when_do_not_stop_the_third(self):
        steps = [step(1, "temple", 5, {"glas": 500}), step(2, "academy", 7, {"glas": 900}), step(3, "wall", 6, {"wood": 200})]
        self.assertEqual(self.run_plan(steps, arrival=None, skip=True), ["wall"])


if __name__ == "__main__":
    unittest.main()
