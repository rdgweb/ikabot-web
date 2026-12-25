"""N-428: a raid on a player on vacation ends at once with one notice, and no refusal is repeated for good."""
import unittest
from unittest.mock import Mock, patch

from game_client.exceptions import ActionError
from runners import city as CITY
from runners.plunder import REFUSED_TRIES, RaidCityRunner
from services.target_presence import says_on_vacation, target_left

REFUSAL = "Game error: O jogador neste momento está de férias (cidade de origem 98002)"
NEXT = [{"city": "18", "island": "22", "source": "4", "owner": "1"}]


class RaidTests(unittest.TestCase):
    def setUp(self):
        self.raid = RaidCityRunner(Mock(), Mock())
        self.raid.log, self.raid.interaction_sent = Mock(), Mock()
        self.raid.is_ip_sharing_refusal = Mock(return_value=False)
        self.client = Mock()
        self.raid._get_client = Mock(return_value=self.client)
        self.raid._get_snapshot = Mock(return_value={"cities": []})
        self.raid._get_available_units = Mock(return_value={308: 40})
        self.raid._ship_plan = Mock(return_value=Mock(share=10, troops=1, departure=80))
        self.raid._storage_gate = self.raid.interaction_gate = Mock(return_value=None)
        self.island("")
        self.inp = {"target_city_id": "17", "island_id": "22", "source_city_id": "4", "units": {"308": 40}, "transporters": 10,
                    "target_owner_id": "1", "raid_target": {"city": "17", "owner": "1", "name": "Polis"}}

    def island(self, state):
        self.client.fetch_island_by_id.return_value = {"island_id": "22", "cities": [{"id": "17", "owner_id": "1", "state": state}]}

    def send(self, refusal=None, **more):
        self.client.plunder_land.side_effect = ActionError(refusal) if refusal else None
        self.client.plunder_land.return_value = {"travel_seconds": 600, "transporters": 10}
        return self.raid._phase_send("j", "g", "a", {**self.inp, **more})

    def notice(self):
        self.raid.hub.send_notification.assert_called_once()
        return self.raid.hub.send_notification.call_args.kwargs

    def test_the_island_shows_the_vacation_and_nothing_is_sent(self):
        self.island("vacation")
        result = self.send()
        self.assertEqual((result.success, bool(result.reschedule_seconds)), (True, False))
        self.client.plunder_land.assert_not_called()
        self.assertEqual(self.raid.hub.update_city_state.call_args.kwargs["owner_id"], "1")
        self.assertEqual(self.raid.hub.update_city_state.call_args.kwargs["state"], "vacation")
        notice = self.notice()
        self.assertEqual((notice["event"], notice["title"]), ("raid_ended", "Alvo de férias: Polis"))
        self.assertIn("nenhuma tropa saiu", notice["body"])

    def test_the_refusal_of_the_game_ends_it_too(self):
        result = self.send(REFUSAL)
        self.assertEqual((result.success, bool(result.reschedule_seconds)), (True, False))
        self.assertEqual(self.client.plunder_land.call_count, 1)
        self.notice()
        self.assertFalse([c for c in self.raid.log.call_args_list if c.args[1] == "error"])

    def test_the_queue_goes_on_and_the_fleet_comes_back(self):
        queue = {"raid_position": 1, "raid_queue": NEXT}
        self.assertEqual(self.send(REFUSAL, **queue).reschedule_inputs, {"_advance_raid": True})
        self.assertIn("próximo alvo", self.notice()["body"])
        self.assertEqual(self.send(REFUSAL, _blockade_origin="4", **queue).reschedule_inputs["_phase"], "recall_fleet")

    def test_without_the_owner_or_the_hub_it_still_ends(self):
        self.raid.hub.update_city_state.side_effect = self.raid.hub.send_notification.side_effect = OSError("x")
        result = self.send(REFUSAL, target_owner_id="", raid_target=None)
        self.assertEqual(self.raid.hub.update_city_state.call_args.kwargs["game_city_id"], "17")
        self.assertTrue(result.success and not result.reschedule_seconds)

    def test_another_refusal_is_tried_a_few_times_and_fails_once(self):
        state = {}
        for turn in range(1, REFUSED_TRIES):
            result = self.send("Game error: Qualquer motivo (cidade de origem 4)", **state)
            self.assertEqual((result.success, result.reschedule_seconds, result.reschedule_inputs["_refused"]), (True, 300, turn))
            state = {"_refused": turn}
        last = self.send("Game error: Qualquer motivo (cidade de origem 4)", **state)
        self.assertEqual((last.success, bool(last.reschedule_seconds)), (False, False))
        self.assertIn("Qualquer motivo", [c.args[2] for c in self.raid.log.call_args_list if c.args[1] == "error"][0])
        self.raid.hub.send_notification.assert_not_called()                             # the failed job already tells

    def test_with_a_queue_the_last_refusal_gives_way_to_the_next_city(self):
        result = self.send("Game error: Motivo", _refused=REFUSED_TRIES - 1, raid_position=1, raid_queue=NEXT)
        self.assertEqual(result.reschedule_inputs, {"_advance_raid": True})
        self.assertEqual(self.notice()["title"], "Roubo recusado pelo jogo: Polis")

    def test_no_action_points_is_a_wait_and_a_lost_connection_is_no_refusal(self):
        waiting = self.send("Game error: A cidade não tem mais pontos de ação disponíveis!", _refused=2)
        self.assertEqual((waiting.success, waiting.reschedule_seconds, waiting.reschedule_inputs["_refused"]), (True, 900, 2))
        self.assertEqual(self.send("Read timed out", _refused=2).reschedule_seconds, 300)

    def test_a_departure_forgets_the_refusals_before_it(self):
        self.assertEqual(self.send(_refused=2).reschedule_inputs["_refused"], 0)


class ReadingTests(unittest.TestCase):
    def test_only_the_target_on_its_own_island_counts(self):
        island = {"island_id": "22", "cities": [{"id": "17", "owner_id": "1", "state": "vacation"}, {"id": "18", "owner_id": "2", "state": ""}]}
        self.assertEqual(target_left(island, "22", "17", "1"), "target_vacation")
        self.assertEqual(target_left(island, "22", "17", "9"), "target_owner_changed")
        self.assertEqual((target_left(island, "22", "18", "2"), target_left(island, "23", "17", "1")), ("", ""))
        self.assertTrue(says_on_vacation(REFUSAL))
        self.assertFalse(says_on_vacation("Game error: Acesso restrito"))


class PlanWaitTests(unittest.TestCase):
    """The city of the report: sulfur on its way, crystal days away. The substitute work has days, not half an hour."""

    def wait(self, missing, arrivals=(), support=None):
        runner = CITY.ConstructionPlanRunner.__new__(CITY.ConstructionPlanRunner)
        runner.log, runner._support_entries_by_city = Mock(), {}
        runner._last_arrival_seconds = None
        runner._get_snapshot = lambda *a: {"base_snapshot": {}}
        runner.resolve_credentials = lambda *a, **k: {"x": 1}
        runner.get_or_login_game_client = lambda *a, **k: object()
        runner.save_game_client = lambda *a, **k: None
        runner._spawn_transport_cover = lambda **k: False
        runner._fastest_ship_seconds = lambda *a: 3600
        city = {"id": "1", "name": "Polis", "crystal": 0, "production": {"crystal": 10}}
        with patch.object(CITY, "incoming_cargo_to_city", lambda client, cid: list(arrivals)), \
                patch.object(CITY, "_city_prod_per_hour", lambda c: {"glas": 10}):
            answer = runner._handle_missing_resources(
                job={"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": {"auto_market_buy": False}},
                pending={"city_name": "Polis", "building_name": "Depósito", "next_level": 3}, cities=[city], city=city,
                missing=missing, support_by_city=support or {})
        return answer, runner._last_arrival_seconds

    def test_another_resource_arriving_soon_does_not_shorten_the_wait(self):
        answer, arrival = self.wait({"glas": 500, "sulfur": 300}, arrivals=[(600, {"sulfur": 5000})])
        self.assertEqual(answer[2]["resource_wait_reason"], "incoming_transport")
        self.assertLess(answer[0], 1800)                                               # the cycle still wakes for it
        self.assertEqual(arrival, 50 * 3600)

    def test_when_what_arrives_is_enough_the_work_waits_for_it(self):
        _answer, arrival = self.wait({"glas": 500}, arrivals=[(600, {"glas": 5000})])
        self.assertIsNone(arrival)


if __name__ == "__main__":
    unittest.main()
