"""N-419: the Workshop researches exactly what was chosen -- the right units, branches and levels, with the gold reserve
kept -- and says so when nothing is left, when the game does not allow it yet and when the game refused to start."""
import time
import unittest
from unittest.mock import MagicMock, patch

import runners.military as military
from game_client.actions.base_action import header_gold
from game_client.actions.workshop import WorkshopAction
from runners.military import WORKSHOP_UNIT_IDS, UpgradeUnitsRunner, unit_limits, what_is_left

NAMES = {301: "Fundeiro", 303: "Hoplita", 304: "Carabineiro", 307: "Aríete", 309: "Balão-Bombardeiro", 312: "Girocóptero",
         216: "Aríete a Vapor", 204: "Cargueiro"}


def branch(level, *, top=False, blocked="", gold=1000, crystal=100, hours=1):
    out = {"upgradeTypeName": "Melhorar", "upgradeTypeDesc": "Dano", "errorText": blocked, "currentLevel": {"upgradeLevel": level}}
    if not top:
        out["nextLevel"] = {"upgradeName": "x", "upgradeLevel": level + 1, "upgradeEffect": 5, "goldCosts": gold,
                            "crystalCosts": crystal, "duration": f"{hours}h"}
    return out


def workshop(units, *, gold=10_000_000, busy=0):
    """units: {id: {"offensive": branch(), ...}} -> the state the agent reads."""
    data = {"completeData": {str(uid): branches for uid, branches in units.items()},
            "unitDetails": {str(uid): {"unitName": NAMES[uid]} for uid in units}}
    if busy:
        data["inProgress"] = {"endTime": int(time.time()) + busy, "currentdate": int(time.time())}
    return WorkshopAction.__new__(WorkshopAction)._parse_template_data(data, gold=gold)


def both(level=3, **kw):
    return {"offensive": branch(level, **kw), "defensive": branch(level, **kw)}


def target(key, attack=None, defense=None, **kw):
    return {"key": key, "attack_max": attack, "defense_max": defense, **kw}


class RunnerCase(unittest.TestCase):
    def run_job(self, inputs, states, *, cities=((1, "Atena"),), crystal=1_000_000, support=(), incoming=(), snapshot=None):
        """states: {city id: [state read, state after the start...]}."""
        runner = UpgradeUnitsRunner.__new__(UpgradeUnitsRunner)
        runner.hub, runner.logs = MagicMock(), []
        runner.log = lambda jid, level, message: runner.logs.append(message)
        snapshot = snapshot or {"cities": [{"id": cid, "name": name, "buildings": [{"building": "workshop", "position": 9}]}
                                           for cid, name in cities]}
        runner.hub.get_snapshot.return_value = snapshot
        runner.hub.get_transport_support.return_value = {"entries": list(support)}
        runner.hub.get_construction_reservations.return_value = {"reservations": {}}
        runner.resolve_credentials = MagicMock(return_value={"x": 1})
        runner.save_game_client = MagicMock()
        client = MagicMock()
        queues = {cid: list(items) for cid, items in states.items()}
        client.get_workshop_state.side_effect = lambda cid, pos: queues[cid].pop(0)
        runner.get_or_login_game_client = MagicMock(return_value=client)
        with patch.object(military, "change_current_city"), \
                patch.object(military, "fetch_city_state", return_value=MagicMock(available_resources={"crystal": crystal})), \
                patch.object(military, "incoming_cargo_to_city", return_value=list(incoming)):
            result = runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": inputs})
        started = [(c.args[2], c.kwargs["upgrade_type"]) for c in client.start_workshop_improvement.call_args_list]
        return result, started, runner


class ChoiceTests(RunnerCase):
    def test_every_unit_of_the_form_is_recognised_by_its_id_in_any_language(self):
        for uid in (304, 307, 309, 312, 216):
            key = next(k for k, v in WORKSHOP_UNIT_IDS.items() if v == uid)
            _, started, _ = self.run_job({"unit_targets": [target(key, 0, 0)]},
                                         {1: [workshop({301: both(), uid: both()}), workshop({}, busy=3600) or {"in_progress": True}]})
            self.assertEqual(started, [(uid, "offensive")], key)

    def test_the_highest_level_and_the_unmarked_branch_are_respected(self):
        limits = unit_limits([target("hoplita", 5, None), target("cargueiro", None, None, capacity_max=2), {"key": "fundeiro", "max_level": 4}])
        self.assertEqual(limits["hoplita"], {"offensive": 5, "defensive": -1, "capacity": -1})
        self.assertEqual(limits["cargueiro"], {"offensive": -1, "defensive": -1, "capacity": 2})
        self.assertEqual(limits["fundeiro"]["offensive"], 4)
        result, started, runner = self.run_job({"unit_targets": [target("hoplita", 5, None)]}, {1: [workshop({303: both(5)})]})
        self.assertEqual((started, result.data["status"], result.reschedule_seconds), ([], "complete", 0))

    def test_a_unit_that_was_not_chosen_is_never_researched(self):
        cheap, dear = both(4, gold=10, crystal=10), both(4, gold=90_000)
        _, started, _ = self.run_job({"unit_targets": [target("hoplita", 0, 0)], "priority_mode": "cheapest_first"},
                                     {1: [workshop({301: cheap, 303: dear}), workshop({303: dear}, busy=3600)]})
        self.assertEqual(started, [(303, "offensive")])


class GoldTests(RunnerCase):
    def test_the_gold_is_read_as_the_game_sends_it(self):
        self.assertEqual(header_gold("2467246.8665555785"), 2_467_246)
        self.assertEqual([header_gold(v) for v in (52247704, "52247704", None, "", "1.234.567")], [52247704, 52247704, 0, 0, 1234567])
        payload = [["updateGlobalData", {"headerData": {"gold": "45000100.25"}}],
                   ["updateTemplateData", {"completeData": {"303": both()}, "unitDetails": {}}]]
        action = WorkshopAction.__new__(WorkshopAction)
        action.client = MagicMock()
        self.assertEqual(action._parse_state_payload(payload)["gold"], 45_000_100)

    def test_the_gold_reserve_holds(self):
        for gold in (44_000_000, 45_000_500):          # below the reserve, and above it but not after paying
            result, started, _ = self.run_job({"unit_targets": [target("hoplita", 0, 0)], "min_gold_reserve": 45_000_000},
                                              {1: [workshop({303: both()}, gold=gold)]})
            self.assertEqual((started, result.reschedule_seconds), ([], 1800))

    def test_a_research_under_way_is_waited_for_even_below_the_reserve(self):
        result, _, _ = self.run_job({"unit_targets": [], "min_gold_reserve": 45_000_000}, {1: [workshop({303: both()}, gold=5, busy=7200)]})
        self.assertAlmostEqual(result.reschedule_seconds, 7290, delta=3)


class EndTests(RunnerCase):
    def test_what_the_building_level_blocks_is_waited_for_not_called_complete(self):
        blocked = both(3, blocked="Nível do edifício insuficiente!")
        for targets in ([], [target("hoplita", 0, 0)]):
            result, started, runner = self.run_job({"unit_targets": targets}, {1: [workshop({303: blocked})]})
            self.assertEqual((started, result.data["status"], result.reschedule_seconds), ([], "running", 6 * 3600))
            self.assertIn("nao libera", " ".join(runner.logs))

    def test_a_chosen_unit_the_workshop_does_not_show_yet_is_waited_for(self):
        self.assertEqual(what_is_left(workshop({303: both(5)})["units"], unit_limits([target("hoplita", 5, 5), target("balao", 0, 0)])),
                         {"ready": [], "blocked": [], "missing": ["balao"]})

    def test_everything_chosen_at_the_top_ends_the_job(self):
        done, _, _ = self.run_job({"unit_targets": []}, {1: [workshop({303: both(9, top=True)})]})
        self.assertEqual((done.data["status"], done.reschedule_seconds), ("complete", 0))
        partial = {**workshop({303: both(9, top=True)}), "partial": True}       # the ships were not read
        again, _, _ = self.run_job({"unit_targets": []}, {1: [partial]})
        self.assertEqual(again.data["status"], "running")

    def test_a_start_the_game_refused_is_not_reported_as_started(self):
        state = workshop({303: both()})
        result, started, runner = self.run_job({"unit_targets": []}, {1: [state, state]})
        self.assertEqual((len(started), result.data["started"], result.reschedule_seconds), (1, [], 1800))
        self.assertIn("nao iniciou", " ".join(runner.logs))

    def test_the_level_is_only_saved_after_the_research_ends(self):
        _, _, runner = self.run_job({"unit_targets": []}, {1: [workshop({303: both(3)}), workshop({303: both(3)}, busy=3600)]})
        self.assertEqual(runner.hub.patch_snapshot_base.call_args.args[1]["unit_improvements"]["303"], {"offensive": 3, "defensive": 3})


class TwoCitiesTests(RunnerCase):
    CITIES = ((1, "Atena"), (2, "Esparta"))

    def test_two_workshops_never_pick_the_same_branch(self):
        units = {303: both()}
        result, started, _ = self.run_job({"unit_targets": []}, {c: [workshop(units), workshop(units, busy=3600)] for c in (1, 2)}, cities=self.CITIES)
        self.assertEqual(started, [(303, "offensive"), (303, "defensive")])
        self.assertEqual(set(result.reschedule_inputs["workshop_running"]), {"1", "2"})

    def test_the_second_city_waits_when_only_that_branch_is_left(self):
        units = {303: {"offensive": branch(3)}}
        result, started, _ = self.run_job(
            {"unit_targets": [], "workshop_running": {"1": {"unit_id": 303, "branch": "offensive", "until": int(time.time()) + 3600}}},
            {1: [workshop(units, busy=3600)], 2: [workshop(units)]}, cities=self.CITIES)
        self.assertEqual((started, result.data["status"]), ([], "running"))
        self.assertGreater(result.reschedule_seconds, 3000)


class CrystalTests(RunnerCase):
    SNAPSHOT = {"cities": [{"id": 1, "name": "Atena", "buildings": [{"building": "workshop", "position": 9}]},
                           {"id": 2, "name": "Esparta", "resources": {"crystal": 500_000}}]}

    def ask(self, support=(), incoming=()):
        _, started, runner = self.run_job({"unit_targets": []}, {1: [workshop({303: both(3, crystal=40_000)})]}, crystal=10_000,
                                          support=support, incoming=incoming, snapshot=self.SNAPSHOT)
        self.assertEqual(started, [])
        return [c.kwargs["inputs"]["crystal"] for c in runner.hub.spawn_job.call_args_list]

    def test_the_missing_crystal_is_asked_once(self):
        waiting = {"to_city": "1", "monitor_mode": "", "resources": {"crystal": 30_000}}
        self.assertEqual(self.ask(), [30_000])
        self.assertEqual(self.ask(support=[waiting]), [])                                         # still waiting for ships
        self.assertEqual(self.ask(support=[{**waiting, "to_city": "5"}]), [30_000])               # another city's
        self.assertEqual(self.ask(support=[{**waiting, "resources": {"crystal": 10_000}}]), [20_000])
        self.assertEqual(self.ask(support=[{**waiting, "monitor_mode": "arrival_check"}], incoming=[(600, {"glas": 30_000})]), [])


if __name__ == "__main__":
    unittest.main()
