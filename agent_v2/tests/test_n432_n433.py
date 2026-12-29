import unittest
from unittest.mock import Mock, patch

from game_client.actions.military import FetchCombatReportsAction
from game_client.exceptions import ActionError
from runners.plunder import RaidCityRunner
from services import raid_naval as sea
from services.combat_watch import watch_combats


class NavalTests(unittest.TestCase):
    def setUp(self):
        self.runner = RaidCityRunner(Mock(), Mock())
        self.runner.log = self.runner.interaction_sent = Mock()
        self.runner.is_ip_sharing_refusal = Mock(return_value=False)
        self.client = Mock()
        self.runner._get_client = Mock(return_value=self.client)
        self.runner._get_snapshot = Mock(return_value={"cities": [{"id": 4, "island_id": 23}]})
        self.runner._get_available_units = Mock(return_value={308: 40})
        self.runner._ship_plan = Mock(return_value=Mock(share=10, troops=1, departure=80))
        self.runner._storage_gate = self.runner.interaction_gate = Mock(return_value=None)
        self.client.fetch_island_by_id.return_value = {"island_id": "22", "cities": [{"id": "17", "owner_id": "1"}]}
        self.client.fetch_blockade_view.return_value = {"travel_seconds": 50000}
        self.client.fetch_plunder_view.return_value = {"travel_seconds": 21600}
        self.client.fetch_combat_reports.return_value = []
        self.now = 1800000000
        self.eta = self.now + 43200
        self.move = {"origin": {"cityId": 4}, "target": {"cityId": 17}, "mission": "blockade",
                     "is_own": True, "event_time": self.eta}
        self.client.fetch_military_advisor.side_effect = lambda *_: {"movement_details": [self.move] if self.client.blockade_fleet.called else []}
        self.inp = {"target_city_id": "17", "island_id": "22", "source_city_id": "4", "units": {"308": 40},
                    "transporters": 10, "needs_blockade": True, "blockade_fleet_units": {"216": 2},
                    "garrison_report": {"date": "28/12/2026"}, "observed_fleet": {"218": 1, "219": 1}}
        self.duration = 21600
        self.sent = 0
        def send(**kwargs):
            decision = kwargs["check_route"]("sendArmyPlunderSea", self.duration)
            if decision:
                return {"naval_hold": decision}
            self.sent += 1
            return {"travel_seconds": self.duration, "transporters": 10}
        self.client.plunder_land.side_effect = send

    def dispatch(self, at, inputs):
        with patch("time.time", return_value=at):
            return self.runner._phase_send("j", "g", "a", inputs)

    def test_12h_fleet_6h_army_then_poseidon_halves_duration(self):
        first = self.dispatch(self.now, self.inp)
        self.assertEqual(first.reschedule_seconds, 22200)
        self.assertEqual(self.sent, 0)
        self.duration = 10800
        second = self.dispatch(self.now + 22200, first.reschedule_inputs)
        self.assertEqual((second.reschedule_seconds, self.sent), (10800, 0))
        third = self.dispatch(self.now + 33000, second.reschedule_inputs)
        self.assertEqual((third.reschedule_inputs["_phase"], self.sent), ("check_battle", 1))
        self.client.blockade_fleet.assert_called_once()

    def test_12h_fleet_6h_army_without_miracle(self):
        first = self.dispatch(self.now, self.inp)
        self.dispatch(self.now + 22200, first.reschedule_inputs)
        self.assertEqual(self.sent, 1)
        self.client.blockade_fleet.assert_called_once()

    def test_unknown_or_front_line_requires_confirmation(self):
        for fleet in ({}, {"216": 1}, {"218": 1, "210": 1}, {"999": 1}):
            self.assertFalse(sea.can_coordinate({**self.inp, "observed_fleet": fleet}))
        first = self.dispatch(self.now, {**self.inp, "observed_fleet": {"216": 2}})
        self.assertEqual(first.reschedule_seconds, 43320)
        self.client.fetch_military_advisor.side_effect = None
        self.client.fetch_military_advisor.return_value = {"movement_details": [], "port_occupied": True,
            "occupied_ports_html": '<tr><td><a href="?view=island&cityId=177">Outro</a></td></tr>'}
        state = first.reschedule_inputs
        for i in range(sea.MAX_CHECKS):
            step = self.dispatch(self.eta + 120 * (i+1), state)
            state = step.reschedule_inputs
        self.assertFalse(step.success)
        self.assertEqual(self.sent, 0)
        self.client.blockade_fleet.assert_called_once()

    def test_same_island_does_not_block_even_in_old_wait(self):
        self.runner._get_snapshot.return_value["cities"][0]["island_id"] = 22
        self.client.plunder_land.side_effect = None
        self.client.plunder_land.return_value = {"travel_seconds": 900}
        self.dispatch(self.now, {**self.inp, "_blockade_origin": "4"})
        self.client.blockade_fleet.assert_not_called()
        check = self.client.plunder_land.call_args.kwargs["check_route"]
        self.assertIsNone(check("sendArmyPlunderLand", 900))
        self.assertFalse(check("sendArmyPlunderSea", 900).success)

    def test_confirmed_window_is_based_on_battle_not_poll(self):
        from datetime import datetime
        first = self.dispatch(self.now, self.inp)
        self.client.fetch_military_advisor.side_effect = None
        self.client.fetch_military_advisor.return_value = {"movement_details": []}
        self.client.fetch_combat_reports.return_value = [{"combat_id": 123, "city_id_target": 17, "result": "victory"}]
        self.client.fetch_combat_report_detail.return_value = {
            "defender": "Pedro9878", "date": datetime.fromtimestamp(self.eta, sea.ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y %H:%M:%S"),
            "html": "Batalha no mar perto de ENZO. As tropas restantes do exército do Pedro9878 se retiraram por este não ter mais unidades para combater na linha de batalha principal."}
        self.duration = 13800 - 120 + 1
        step = self.dispatch(self.eta + 120, first.reschedule_inputs)
        self.assertEqual(step.reschedule_inputs["_scatter_at"], self.eta)
        self.assertEqual(self.sent, 0)
        self.assertEqual(step.reschedule_seconds, 14400 - 120 + 30)
        self.assertEqual(sea.dispatch_delay(self.eta + 120, self.duration - 1, self.eta, confirmed=True), 0)
        self.dispatch(self.eta + 14430, step.reschedule_inputs)
        self.assertEqual(self.client.blockade_fleet.call_count, 2)

    def test_defeat_and_other_reports_do_not_release_the_attack(self):
        first = self.dispatch(self.now, self.inp)
        self.client.fetch_military_advisor.side_effect = None
        self.client.fetch_military_advisor.return_value = {"movement_details": []}
        self.client.fetch_combat_reports.return_value = [
            {"combat_id": 40, "city_id_target": 17, "result": "victory"},
            {"combat_id": 41, "city_id_target": 17, "result": "defeat"}]
        from datetime import datetime
        self.client.fetch_combat_report_detail.return_value = {
            "html": "Batalha no mar perto de ENZO",
            "date": datetime.fromtimestamp(self.eta, sea.ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y %H:%M:%S")}
        result = self.dispatch(self.eta + 30, first.reschedule_inputs)
        self.assertFalse(result.success)
        self.assertIn("Derrota", result.data["reason"])
        self.assertEqual(self.sent, 0)

    def test_only_the_right_occupied_port_releases_the_raid(self):
        self.client.fetch_military_advisor.side_effect = None
        self.client.fetch_military_advisor.return_value = {
            "occupied_ports_html": '<tr><td><a href="?view=island&amp;cityId=17">ENZO</a></td></tr>'}
        self.dispatch(self.now, self.inp)
        self.client.blockade_fleet.assert_not_called()
        self.assertEqual(self.sent, 1)

    def test_wrong_origin_or_manual_plunder_is_not_the_blockade(self):
        for move in ({**self.move, "origin": {"cityId": 8}}, {**self.move, "mission": "plunder"},
                     {**self.move, "is_returning": True}):
            self.assertEqual(sea.fleet_eta({"movement_details": [move]}, "4", "17", self.now), 0)


class ManualReportsTests(unittest.TestCase):
    def test_no_marker_pagination_and_deduplication(self):
        client = Mock()
        def row(i):
            return f'<tr class="green"><td><a href="?view=island&amp;cityId=17">ENZO</a><a href="?combatId={i}">x</a></td></tr>'
        first = "".join(row(i) for i in range(1,21)) + '<a href="?view=militaryAdvisorCombatList&amp;page=2">2</a>'
        client._request.return_value.json.side_effect = [
            [["changeView", ["militaryAdvisorCombatList", first]]],
            [["changeHTML", {"list": row(20)+row(21)}]]]
        reports = FetchCombatReportsAction(client).execute(1, limit=100)
        self.assertEqual((len(reports), reports[-1]["city_id_target"]), (21, 17))
        self.assertEqual(client._request.call_args.kwargs["params"]["page"], "2")

    def test_unrecognized_response_does_not_count_as_empty(self):
        client = Mock()
        client._request.return_value.json.return_value = [["changeView", ["login", "<div>Login</div>"]]]
        with self.assertRaises(ActionError):
            FetchCombatReportsAction(client).execute(1)
        client._request.return_value.json.return_value = [["changeView", ["list", "<b>Relatórios de combate (0)</b>"]]]
        self.assertEqual(FetchCombatReportsAction(client).execute(1), [])

    def test_summary_only_retried_after_failed_delivery(self):
        client, hub = Mock(), Mock()
        client.fetch_combat_reports.return_value = [{"combat_id": 33, "result": "victory", "rounds": 1}]
        client.fetch_combat_detailed_report.return_value = {"rounds": []}
        client.fetch_combat_report_detail.return_value = {"html": "Batalha no mar", "date": "27.12.2026 03:42:23"}
        hub.save_combat_report.side_effect = [RuntimeError(), {"finished": True}]
        state = None
        for _ in range(3):
            state = watch_combats(client, hub, game_account_id="x", city_id=1, state=state)["state"]
        self.assertEqual(hub.save_combat_report.call_count, 2)
        self.assertTrue(hub.save_combat_report.call_args.args[1]["silent"])
