"""N-434: Poseidon and Hermes come before the ships, when the hub says so."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from runners import miracle_speed
from runners.miracle_speed import HERMES, POSEIDON, ask_hub, before_shipment, tell_hub

JOB = {"job_id": "j1", "account_id": "a1", "game_account_id": "ga1", "miracle_rules": {}}


def _snapshot(*names):
    return {"cities": [{"id": 7 + i, "island_id": i, "miracle_state": {"wonder_name": name, "temple_position": 5}}
                       for i, name in enumerate(names)]}


class ShipmentMiracleTests(unittest.TestCase):
    def setUp(self):
        miracle_speed._raid_attempts.clear()
        self.addCleanup(miracle_speed._raid_attempts.clear)
        self.runner, self.client = MagicMock(), MagicMock()
        self.client.get_temple_miracle_state.side_effect = lambda city, _pos: {
            "wonder_name": POSEIDON if city == 7 else HERMES, "activate_state": "enabled"}
        self.client.activate_miracle.return_value = {"activate_state": "hidden", "duration_text": "Ativado por 4h !"}

    def ask(self, answer, freighters=False):
        self.runner.hub.sea_decision.return_value = answer
        return before_shipment(self.runner, self.client, JOB, lambda: _snapshot(POSEIDON, HERMES), ships=30,
                               freighters=freighters, seconds=7200, free=80)

    def test_activates_what_the_hub_asks_and_reopens_the_form(self):
        note, reopened = self.ask({"activate": [{"name": POSEIDON}, {"name": HERMES}], "state": "ready", "left": 0,
                                   "reason": "30 barcos saindo"})
        self.assertTrue(reopened)
        self.assertEqual((note["activated"], note["state"], note["reason"]), (True, "activated", "30 barcos saindo"))
        self.assertEqual([c.args for c in self.client.activate_miracle.call_args_list], [(7, 5), (8, 5)])
        saved = self.runner.hub.update_snapshot.call_args.args[1]["cities"]
        self.assertEqual([c["miracle_state"]["last_status"] for c in saved], ["activated_shipment"] * 2)
        self.assertEqual(self.runner.hub.sea_decision.call_args.args[1],
                         {"kind": "ship", "seconds": 7200, "ships": 30, "freighters": False, "free": 80})

    def test_kept_active_or_small_sends_without_touching_the_temple(self):
        for state in ("kept", "active", "small", "regen", "none", "off"):
            note, reopened = self.ask({"activate": [], "state": state, "left": 60, "reason": "x"})
            self.assertFalse(reopened)
            self.assertEqual(note["state"], state)
        self.client.get_temple_miracle_state.assert_not_called()

    def test_the_shipment_goes_on_without_the_hub_or_the_confirmation(self):
        self.runner.hub.sea_decision.side_effect = OSError
        self.assertEqual(before_shipment(self.runner, self.client, JOB, dict, ships=30, freighters=False, seconds=7200,
                                         free=80), ({}, False))
        self.runner.hub.sea_decision.side_effect = None
        self.client.activate_miracle.return_value = {"activate_state": "enabled"}
        note, reopened = self.ask({"activate": [{"name": POSEIDON}], "state": "ready", "left": 0, "reason": "x"})
        self.assertTrue(reopened)
        self.assertEqual((note["activated"], note["state"]), (False, "failed"))

    def test_an_older_hub_or_a_strange_answer_decides_nothing(self):
        for answer in (None, {}, {"activate": True}, MagicMock()):
            self.runner.hub.sea_decision.return_value = answer
            self.assertIsNone(ask_hub(self.runner, "j1", "ship", 600))
        self.assertIsNone(ask_hub(self.runner, "j1", "ship", 0))

    def test_a_failed_record_never_stops_the_job(self):
        self.runner.hub.sea_departure.side_effect = OSError
        tell_hub(self.runner, "j1", "ship", None, seconds=600)


class DispatchOrderTests(unittest.TestCase):
    """The whole shipment: ask, activate, open the form again, send, record."""

    def dispatch(self, answer, second_plan=None):
        from runners import resources
        order = []

        def plan(travel, normal, amount=15000):
            place = lambda name: SimpleNamespace(city_id="1", city_name=name, available_resources={"wood": 50000}, free_space={"wood": 50000})
            return SimpleNamespace(total_dispatched=amount, total_requested=15000, dispatched={"wood": amount}, remaining={"wood": 0},
                                   requested={"wood": 15000}, free_transporters=80, ship_capacity=500, effective_ship_capacity=500,
                                   capacity_percent=100, origin=place("Porto"), destination=place("Mina"),
                                   eta={"queue_seconds": 0, "loading_seconds": 300, "travel_seconds": travel,
                                        "normal_travel_seconds": normal, "total_seconds": travel + 300})
        plans = [plan(7200, 7200), second_plan or plan(3600, 7200)]
        runner = resources.SendResourcesRunner(MagicMock(), MagicMock())
        runner.log = MagicMock()
        runner.hub.sea_decision.return_value = answer
        runner.hub.sea_departure.side_effect = lambda *_a: order.append("record")
        runner.resolve_credentials = runner.get_or_login_game_client = MagicMock()

        def temple(*_args, done=None, **_kwargs):
            order.append("activate")
            done.append(POSEIDON)
            return True
        with patch.object(resources, "prepare_transport", side_effect=lambda *_a, **_k: order.append("form") or plans.pop(0)), \
                patch.object(resources, "submit_transport", side_effect=lambda *_a, **_k: order.append("send") or
                             {"ok": True, "feedbacks": []}), \
                patch.object(miracle_speed, "before_sea_raid", side_effect=temple):
            result = runner._dispatch_transport(JOB, {"from_city": "1", "to_city": "2", "wood": 15000})
        return runner, order, result

    def test_the_miracle_comes_before_the_ships(self):
        runner, order, _ = self.dispatch({"activate": [{"name": POSEIDON}], "state": "ready", "left": 0, "reason": "x"})
        self.assertEqual(order, ["form", "activate", "form", "send", "record"])
        sent = runner.hub.sea_departure.call_args.args[1]
        self.assertEqual((sent["seconds"], sent["normal_seconds"], sent["ships"], sent["activated"]), (3600, 7200, 30, True))
        monitor = runner.hub.spawn_job.call_args.kwargs            # only the arrival check, by the faster time
        self.assertEqual((runner.hub.spawn_job.call_count, monitor["action_code"], monitor["inputs"]["eta_travel_seconds"]), (1, 2, 3600))

    def test_nothing_to_activate_sends_at_once(self):
        _, order, _ = self.dispatch({"activate": [], "state": "kept", "left": 60, "reason": "guardado"})
        self.assertEqual(order, ["form", "send", "record"])


class FleetMiracleTests(unittest.TestCase):
    def test_fleet_uses_only_the_selected_miracle(self):
        self.addCleanup(miracle_speed._raid_attempts.clear)
        runner, client = MagicMock(), MagicMock()
        snap = {"cities": [{"id": 7, "miracle_state": {"wonder_name": POSEIDON}},
                           {"id": 8, "miracle_state": {"wonder_name": HERMES, "temple_position": 5}}]}
        client.get_temple_miracle_state.return_value = {"wonder_name": HERMES, "activate_state": "enabled"}
        client.activate_miracle.return_value = {"wonder_name": HERMES, "activate_state": "disabled"}
        args = (runner, client, snap, "job", "account", "fleet")
        self.assertFalse(miracle_speed.before_attack(*args, [], fleet=True))
        self.assertTrue(miracle_speed.before_attack(*args, [HERMES], fleet=True))
        client.activate_miracle.assert_called_once_with(8, 5)
        self.assertEqual(snap["cities"][-1]["miracle_state"]["last_status"], "activated_fleet")


if __name__ == "__main__":
    unittest.main()
