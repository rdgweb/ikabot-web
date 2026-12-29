"""N-377: characters that share IP may not deal with the same player at the same time (the game refuses).
The campaign keeps one character per player; a spy job that may not go gives the target back."""
import unittest

from runners.world_spy import WorldSpyRunner
from tests.test_world_spy_pass import FakeHub


def target(city, owner):
    return {"game_city_id": city, "city_name": city, "owner_id": owner, "owner_name": f"P{owner}", "missing_missions": [5]}


class CampaignHub(FakeHub):
    def __init__(self, targets, blocked=None):
        super().__init__(targets)
        self.blocked = blocked or {}      # ga -> set of owner ids it may not deal with now
        self.sent = []

    def interaction_check(self, ga, city_ids=(), player_ids=()):
        return {p: {"ok": p not in self.blocked.get(ga, set())} for p in player_ids}

    def spawn_job(self, parent_job_id, **kwargs):
        self.sent.append((kwargs["game_account_id"], kwargs["inputs"]["target_city_id"]))
        return {"new_job_id": f"c{len(self.sent)}"}


def run(hub, inputs):
    runner = WorldSpyRunner.__new__(WorldSpyRunner)
    runner.hub = hub
    runner.execute({"job_id": "round", "game_account_id": "A",
                    "inputs": {"missions": "5", **inputs}})
    return hub


class CampaignTests(unittest.TestCase):
    def test_every_city_of_a_player_goes_to_the_character_that_has_it(self):
        hub = run(CampaignHub([target("1", "77"), target("2", "77"), target("3", "88")]),
                  {"city_ids": "A:10,A:11,B:20,B:21", "__owner_holders": {"77": "B"}})
        by_city = {city: ga for ga, city in hub.sent}
        self.assertEqual((by_city["1"], by_city["2"]), ("B", "B"))
        self.assertEqual(hub.reschedules[-1]["__owner_holders"]["77"], "B")
        self.assertIn(hub.reschedules[-1]["__owner_holders"]["88"], ("A", "B"))

    def test_a_player_waits_for_its_character_instead_of_going_to_another(self):
        hub = run(CampaignHub([target("1", "77")]), {"city_ids": "A:10", "__owner_holders": {"77": "B"}})
        self.assertEqual(hub.sent, [])
        self.assertTrue(any("aguardando esconderijo livre" in m for _, m in hub.logs))

    def test_a_character_the_rule_blocks_is_not_given_the_player(self):
        hub = run(CampaignHub([target("1", "77")], blocked={"A": {"77"}}), {"city_ids": "A:10,B:20"})
        self.assertEqual(hub.sent, [("B", "1")])

    def test_nobody_allowed_leaves_the_player_for_later(self):
        hub = run(CampaignHub([target("1", "77")], blocked={"A": {"77"}, "B": {"77"}}), {"city_ids": "A:10,B:20"})
        self.assertEqual(hub.sent, [])
        self.assertTrue(any("nenhuma conta livre pode interagir" in m for _, m in hub.logs))

    def test_a_blocked_child_frees_its_player(self):
        hub = CampaignHub([target("1", "77")], blocked={"B": {"77"}})
        runner = WorldSpyRunner.__new__(WorldSpyRunner)
        runner.hub = hub
        runner.execute({"job_id": "round", "game_account_id": "A",
                        "progress": {"inbox": [{"child_job_id": "x", "interaction_blocked": True, "owner_id": "77",
                                                "game_account_id": "B", "target_city_id": "1"}]},
                        "inputs": {"missions": "5", "city_ids": "A:10,B:20", "__owner_holders": {"77": "B"}}})
        self.assertEqual(hub.sent, [("A", "1")])


class RefusalTextTests(unittest.TestCase):
    def test_the_game_message_is_recognised(self):
        from runners.base import BaseRunner
        self.assertTrue(BaseRunner.is_ip_sharing_refusal("Infiltração falhou: Não é possível devido ao acordo de partilha de IP."))
        self.assertFalse(BaseRunner.is_ip_sharing_refusal("Sem barcos mercantes livres"))


if __name__ == "__main__":
    unittest.main()


class SpyGiveBackTests(unittest.TestCase):
    def setUp(self):
        from runners.spy import SpyRunner

        class Hub:
            notified, logs = [], []

            def notify_parent(self, root, data):
                self.notified.append((root, data))

            def report_log(self, job_id, level, msg):
                self.logs.append(msg)

        self.runner = SpyRunner.__new__(SpyRunner)
        self.runner.hub = Hub()

    def blocked(self, inputs, stationed=0):
        return self.runner._interaction_blocked("j", inputs, {"wait_seconds": 900, "code": "partner_busy"},
                                                stationed=stationed, in_transit=0, target_city_id="96083",
                                                source_city_id="10", target_owner_id="77", ga_id="B", recovery={"phase": "x"})

    def test_a_campaign_child_with_nothing_there_gives_the_target_back(self):
        result = self.blocked({"__root_job_id": "root"})
        self.assertIsNone(getattr(result, "reschedule_seconds", None) or None)
        self.assertTrue(self.runner.hub.notified[0][1]["interaction_blocked"])
        self.assertEqual(self.runner.hub.notified[0][1]["owner_id"], "77")

    def test_spies_already_there_or_a_job_of_its_own_wait(self):
        self.assertEqual(self.blocked({"__root_job_id": "root"}, stationed=3).reschedule_seconds, 900)
        self.assertEqual(self.blocked({}).reschedule_seconds, 900)


class RescheduleRetryTests(unittest.TestCase):
    def client(self, answers):
        from unittest.mock import patch
        import requests
        from core import hub_client

        hub = hub_client.HubClient.__new__(hub_client.HubClient)
        calls = []

        def post(path, data):
            calls.append(path)
            answer = answers.pop(0)
            if isinstance(answer, int):
                resp = requests.Response()
                resp.status_code = answer
                raise requests.HTTPError(response=resp)
            return answer

        hub._post = post
        self.sleep = patch.object(hub_client.time, "sleep", lambda s: None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)
        return hub, calls

    def test_a_500_is_tried_again(self):
        hub, calls = self.client([500, {"new_job_id": "next"}])
        self.assertEqual(hub.reschedule_job("j", 60)["new_job_id"], "next")
        self.assertEqual(len(calls), 2)

    def test_a_refusal_is_not_tried_again(self):
        import requests
        hub, calls = self.client([400, {"new_job_id": "next"}])
        with self.assertRaises(requests.HTTPError):
            hub.reschedule_job("j", 60)
        self.assertEqual(len(calls), 1)

    def test_three_500s_give_up(self):
        import requests
        hub, calls = self.client([500, 502, 500])
        with self.assertRaises(requests.HTTPError):
            hub.reschedule_job("j", 60)
        self.assertEqual(len(calls), 3)


class SameNameCityTests(unittest.TestCase):
    """20/12: Furret has two cities called "Polis"; the spies of one were counted for the other."""

    def groups(self, target):
        from runners.spy import SpyRunner
        state = {"target_groups": [
            {"owner": "Furret", "city_name": "Polis", "target_city_id": "96659", "count_in_use": 8, "is_waiting": True},
            {"owner": "Furret", "city_name": "Polis", "target_city_id": "", "count_in_use": 3, "is_travelling": True},
        ]}
        return SpyRunner._get_target_groups(SpyRunner.__new__(SpyRunner), state, target, "Polis", "Furret")

    def test_the_group_of_the_other_city_of_the_same_name_is_not_ours(self):
        self.assertEqual([g["count_in_use"] for g in self.groups("96660")], [3])   # only the one without id

    def test_the_group_of_our_city_is_found_by_its_id(self):
        self.assertEqual(sorted(g["count_in_use"] for g in self.groups("96659")), [3, 8])


class BlockadeArrivalTests(unittest.TestCase):
    """20/12: the blockade form gives the transport ships' time; the fleet's real arrival is in the military advisor."""

    def arrival(self, movements):
        import time
        from runners.plunder import RaidCityRunner as PlunderRunner

        class Client:
            def fetch_military_advisor(self, city):
                return {"movement_details": movements(int(time.time()))}

        runner = PlunderRunner.__new__(PlunderRunner)
        return runner._blockade_arrival_secs(Client(), "98022", "23968")

    def test_the_fleet_just_sent_gives_the_wait(self):
        secs = self.arrival(lambda now: [
            {"is_own": True, "mission": "blockade", "origin": {"cityId": 98022}, "target": {"cityId": 23968}, "event_time": now + 20160},          # 5h36
            {"is_own": True, "target": {"cityId": 23967}, "event_time": now + 12000},          # another target
            {"is_own": True, "is_returning": True, "target": {"cityId": 23968}, "event_time": now + 90000}])
        self.assertTrue(20150 <= secs <= 20160)

    def test_nothing_found_falls_back_to_the_form(self):
        self.assertEqual(self.arrival(lambda now: []), 0)
