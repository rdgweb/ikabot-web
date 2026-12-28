import unittest
from unittest.mock import patch, Mock

from runners.spy import _capacity_plan, MAX_NO_PROGRESS, SpyRunner
from runners.world_spy import WorldSpyRunner
from tests.test_interaction_rule import CampaignHub, target
from tests.test_spy_target_left import FakeHub, FakeClient, TARGET


class CapacityTests(unittest.TestCase):
    def test_dispatch_constructs_spy_runner(self):
        from core.runner_registry import get_runner
        runner = get_runner(15)(hub=Mock(), sessions=Mock(), proxy_url="")
        self.assertIsInstance(runner, SpyRunner)

    def test_smaller_team_only_when_safe(self):
        params = {"remainingRisk": 80, "missionData": {"5": {}}}
        with patch("runners.spy.find_best_score_combo", return_value={"agents": 3, "agent_risk": 70}), patch(
                "runners.spy.find_minimum_agents_decoys", return_value={"agents": 2, "decoys": 1}) as safe:
            self.assertEqual(_capacity_plan(params, [5], 3, 8, 35), 3)
            self.assertEqual(safe.call_args.args[0]["remainingRisk"], 0)
            safe.return_value = None
            self.assertIsNone(_capacity_plan(params, [5], 3, 8, 35))
            self.assertEqual(params["remainingRisk"], 80)

    def spy(self, needed, checks=0):
        client = FakeClient({"island_id": "1090", "cities": [TARGET]})
        client.get_safehouse_state = Mock(return_value={"total_spies": 3, "spy_capacity": 3,
                                                        "available_spies": 0, "in_use_spies": 3})
        client.get_spy_mission_data = Mock(return_value={"raw_params": {"missionData": {"5": {}}}})
        runner = SpyRunner.__new__(SpyRunner)
        runner.hub = FakeHub()
        runner.hub.save_safehouse = Mock()
        runner.resolve_credentials = Mock(return_value={"server": "s1"})
        runner.get_or_login_game_client = Mock(return_value=client)
        runner._resolve_safehouse_position = Mock(return_value=19)
        runner.save_game_client = Mock()
        runner._total_needed_projected = Mock(return_value=8)
        runner._maybe_train = Mock(return_value=300)
        with patch("runners.spy._capacity_plan", return_value=needed):
            result = runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "ga", "inputs": {
                "city_id": "98016", "target_city_id": "24921", "island_id": "1090", "target_owner": "LokatoR_",
                "target_city_name": "BOA VIAGEM", "target_owner_id": "102827", "mission_id": "5",
                "__root_job_id": "root", "save_reports": False,
                "__recovery": {"stall_count": checks, "last_state": [3, 3, 0, 0, 0, [5], needed]}}})
        self.assertTrue(result.success, runner.hub.logs)
        return result, runner

    def test_impossible_returns_to_campaign_once(self):
        result, runner = self.spy(None)
        self.assertFalse(result.reschedule_seconds)
        runner._maybe_train.assert_not_called()
        self.assertEqual(runner.hub.parent[0][1]["blocked_source"]["reason"], "capacity")

    def test_temporary_occupancy_waits_but_has_a_limit(self):
        result, _ = self.spy(3)
        self.assertEqual(result.reschedule_seconds, 300)
        result, _ = self.spy(3, MAX_NO_PROGRESS - 1)
        self.assertEqual(result.data["blocked_source"]["reason"], "stalled")

    def campaign(self, cities, denied=None):
        hub = CampaignHub([target("1", "77")], denied)
        runner = WorldSpyRunner.__new__(WorldSpyRunner)
        runner.hub = hub
        with patch.object(hub, "spawn_job", wraps=hub.spawn_job) as spawn:
            runner.execute({"job_id": "round", "game_account_id": "A",
                "inputs": {"city_ids": cities, "missions": "5", "__owner_holders": {"77": "A"}},
                "progress": {"inbox": [{"target_city_id": "1", "source_city_id": "10",
                                        "blocked_source": {"capacity": 3}}]}})
            return hub, spawn

    def test_same_character_first_then_other_eligible_only(self):
        hub, spawn = self.campaign("A:10,A:11,B:20")
        self.assertEqual(spawn.call_args.kwargs["inputs"]["city_id"], "11")
        self.assertEqual(hub.reschedules[-1]["__rejected_sources"], {"1": ["10"]})
        self.assertEqual(self.campaign("A:10,B:20")[0].sent, [("B", "1")])
        self.assertEqual(self.campaign("A:10,B:20", {"B": {"77"}})[0].sent, [])
        hub, _ = self.campaign("A:10")
        self.assertEqual(hub.sent, [])
        self.assertEqual(hub.asked["deferred_targets"], ["1"])

    def test_cancelled_job_cannot_make_another_request(self):
        from core.cancellation import current_stop, JobCancelled
        from threading import Event
        from game_client.client import GameClient
        client = GameClient.__new__(GameClient)
        client._enforce_delay = Mock()
        client.session = Mock()
        stopped = Event()
        token = current_stop.set(stopped)
        try:
            stopped.set()
            with self.assertRaises(JobCancelled):
                client._request("POST", "https://example.invalid")
            client.session.request.assert_not_called()
        finally:
            current_stop.reset(token)
