"""N-412: the diplomacy reading also brings the friends, and a hostile action asks the hub about them."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from game_client.actions.diplomacy import DiplomacyInboxAction, parse_friends
from runners.diplomacy import DiplomacyCheckRunner

RAW = {"1": {"friendId": "501", "name": "Heitor", "position": "2", "activity_state": 1, "lastclick": "1766480000", "ally_tag": "ILIO",
             "vacation_mode": "0", "inactive": False, "banned": 0},
       "2": {"friendId": 77, "name": "Medeia", "position": 1, "activity_state": "2", "lastclick": None, "vacation_mode": "1"},
       "3": {"name": "sem id"}}


def answer(friends=RAW, html="<table class='message'></table>"):
    data = {"time": 1766480100}
    if friends is not None:
        data["friends"] = friends
    return [["updateGlobalData", data], ["changeView", ["diplomacyAdvisor", html]]]


class ParseTests(unittest.TestCase):
    def test_reads_every_field_in_the_order_of_the_game(self):
        found = parse_friends(answer())
        self.assertEqual([f["name"] for f in found], ["Medeia", "Heitor"])
        self.assertEqual(found[1], {"id": "501", "name": "Heitor", "ally": "ILIO", "position": 2, "state": 1, "last_click": 1766480000,
                                    "vacation": False, "inactive": False, "banned": False})
        self.assertTrue(found[0]["vacation"])

    def test_no_list_is_not_the_same_as_no_friends(self):
        self.assertIsNone(parse_friends(answer(None)))
        self.assertIsNone(parse_friends("x"))
        for empty in ([], {}, ""):
            self.assertEqual(parse_friends(answer(empty)), [])
        self.assertEqual(len(parse_friends(answer(json.dumps(RAW)))), 2)


class InboxTests(unittest.TestCase):
    def client(self, payload, extra=None):
        client = MagicMock(_server_url="http://x", _action_request="t")
        client._request.return_value = SimpleNamespace(text=json.dumps(payload))
        client._ajax_get.side_effect = extra if isinstance(extra, Exception) else None
        client._ajax_get.return_value = {"raw": extra}
        return client

    def test_the_inbox_answer_already_brings_the_friends(self):
        client = self.client(answer())
        self.assertEqual(len(DiplomacyInboxAction(client).execute(1)["friends"]), 2)
        client._ajax_get.assert_not_called()

    def test_one_extra_call_when_it_does_not(self):
        client = self.client(answer(None), answer())
        self.assertEqual(len(DiplomacyInboxAction(client).execute(1)["friends"]), 2)
        client._ajax_get.assert_called_once()

    def test_a_failure_with_the_friends_never_loses_the_messages(self):
        result = DiplomacyInboxAction(self.client(answer(None), RuntimeError("down"))).execute(1)
        self.assertEqual((result["friends"], result["messages"]), (None, []))


class RunnerTests(unittest.TestCase):
    def run_it(self, friends, **inputs):
        runner = DiplomacyCheckRunner(MagicMock(), MagicMock())
        client = MagicMock()
        client.get_diplomacy_inbox.return_value = {"messages": [], "friends": friends}
        runner.resolve_credentials = MagicMock(return_value={"x": 1})
        runner.get_or_login_game_client = MagicMock(return_value=client)
        runner.save_game_client = MagicMock()
        runner.hub.save_diplomacy_messages.return_value = {"message_ids": {}}
        return runner, runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g", "inputs": {"city_id": "1", **inputs}})

    def test_friends_are_sent_even_without_messages_and_the_loop_goes_on(self):
        runner, result = self.run_it([])
        runner.hub.save_diplomacy_messages.assert_called_once_with("g", [], friends=[])
        self.assertEqual(result.reschedule_seconds, 3600)

    def test_nothing_read_sends_nothing(self):
        self.run_it(None)[0].hub.save_diplomacy_messages.assert_not_called()

    def test_a_single_reading_does_not_come_back(self):
        self.assertEqual(self.run_it([], once=True)[1].reschedule_seconds, 0)


class GateTests(unittest.TestCase):
    def gate(self, attack):
        runner = DiplomacyCheckRunner(MagicMock(), MagicMock())
        runner.hub.interaction_check.return_value = {"9": {"ok": False, "code": "friend", "player": "Heitor"}}
        return runner, runner.interaction_gate("j", "g", city_id="9", **({"attack": True} if attack else {}))

    def test_an_attack_on_a_friend_is_refused_for_good(self):
        runner, blocked = self.gate(True)
        self.assertTrue(blocked["permanent"])
        self.assertIs(runner.hub.interaction_check.call_args.kwargs["attack"], True)
        self.assertIn("Heitor é amigo", runner.hub.report_log.call_args.args[2])

    def test_troops_to_a_friend_do_not_ask_as_an_attack(self):
        self.assertNotIn("attack", self.gate(False)[0].hub.interaction_check.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
