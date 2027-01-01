"""N-461: fewer game pages for the same work, and the way back when a switch is off."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import switches
from core.proxy import StrictProxySession
from game_client.client import GameClient
from runners.resources import SendResourcesRunner
from services import first_page, resource_transport, ship_wait, short_city

CODE, NEW = "a" * 32, "b" * 32
URL = "https://s78-br.ikariam.gameforge.com/index.php"


def page(city="1", code=CODE, shown=None):
    return (f'<html>currentCityId: {city}, "actionRequest" actionRequest: "{code}" '
            f'[["updateBackgroundData",{{"id":"{shown or city}"}}],["updateTemplateData",[]]]</html>')


def turn(**values):
    switches.update({"system_settings": values})


class Answer:
    def __init__(self, text, status=200):
        self.text, self.status_code, self.headers, self.url, self.content = text, status, {}, URL, text.encode()

    def json(self):
        return json.loads(self.text)


class Base(unittest.TestCase):
    def setUp(self):
        ship_wait._empty.clear()
        self.addCleanup(ship_wait._empty.clear)
        self.addCleanup(switches._values.clear)
        for target in ("time.sleep",):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)

    def client(self, answers):
        """A real client whose network gives these answers; self.asked lists what it asked."""
        client, self.asked = GameClient("ga", MagicMock(), ""), []
        client.session.operation_guard = None
        client.captcha_detector.check_response = lambda _resp: self.captcha
        self.captcha = False

        def send(session, request, **_kwargs):
            self.asked.append((request.method, request.body or ""))
            return answers.pop(0)

        p = patch("requests.Session.send", send)
        p.start()
        self.addCleanup(p.stop)
        p = patch("requests.sessions.Session.resolve_redirects", lambda *a, **k: iter(()))
        p.start()
        self.addCleanup(p.stop)
        return client

    def enter(self, client):
        self.assertTrue(client.is_session_valid("s78-br", {"x": "1"}, raise_on_error=True))
        client.connect("s78-br", cookies={"x": "1"})


class OnePageTests(Base):
    def test_the_page_that_checks_the_session_also_brings_the_code(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page())])
        self.enter(client)
        self.assertEqual((len(self.asked), client._action_request), (1, CODE))

    def test_off_reads_it_twice_as_before(self):
        turn(proxy_one_page=False)
        client = self.client([Answer(page()), Answer(page(code=NEW))])
        self.enter(client)
        self.assertEqual((len(self.asked), client._action_request, first_page.take(client)), (2, NEW, ""))

    def test_a_hub_that_does_not_know_the_switch_changes_nothing(self):
        switches.update({"system_settings": {"snapshot_stale_seconds": 7200}})
        client = self.client([Answer(page()), Answer(page(code=NEW))])
        self.enter(client)
        self.assertEqual(len(self.asked), 2)

    def test_a_dropped_session_is_still_noticed(self):
        """The person entered by the browser and the agent's session fell: the login page never passes for the game."""
        turn(proxy_one_page=True)
        for answer in (Answer("", 302), Answer('<form id="loginForm"> actionRequest')):
            client = self.client([answer])
            self.assertFalse(client.is_session_valid("s78-br", {"x": "1"}, raise_on_error=True))
            self.assertIsNone(client.auth.checked_page)

    def test_a_captcha_page_goes_through_the_usual_request(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page())])
        self.assertTrue(client.is_session_valid("s78-br", {"x": "1"}))
        self.captcha = True
        with patch.object(client, "_refresh_action_request") as usual:
            client.connect("s78-br", cookies={"x": "1"})
        usual.assert_called_once_with()

    def test_the_city_already_open_is_not_opened_again(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page("7"))])
        self.enter(client)
        self.assertEqual(resource_transport.change_current_city(client, 7), CODE)
        self.assertEqual(len(self.asked), 1)

    def test_a_page_showing_another_place_still_opens_the_city(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page("7", shown="2154")), Answer("[]"), Answer(page("7", NEW))])
        self.enter(client)
        self.assertEqual(resource_transport.change_current_city(client, 7), NEW)

    def test_changing_city_takes_the_code_from_the_answer(self):
        turn(proxy_one_page=True)
        changed = json.dumps([["updateGlobalData", {"actionRequest": NEW, "backgroundData": {"id": "9"}}]])
        client = self.client([Answer(page("7")), Answer(changed)])
        self.enter(client)
        self.assertEqual(resource_transport.change_current_city(client, 9), NEW)
        self.assertEqual([method for method, _ in self.asked], ["GET", "POST"])

    def test_an_answer_without_the_code_or_from_another_city_reads_the_page(self):
        turn(proxy_one_page=True)
        for answer in ("[]", "nada", json.dumps([["updateGlobalData", {"backgroundData": {"id": "9"}}]]),
                       json.dumps([["updateGlobalData", {"actionRequest": NEW, "backgroundData": {"id": "7"}}]])):
            client = self.client([Answer(page("7")), Answer(answer), Answer(page("9", "c" * 32))])
            self.enter(client)
            self.assertEqual(resource_transport.change_current_city(client, 9), "c" * 32, answer)

    def test_off_opens_the_city_as_before(self):
        turn(proxy_one_page=False)
        client = self.client([Answer(page("7")), Answer("[]"), Answer(page("7", NEW))])
        client._server_url = URL
        self.assertEqual(resource_transport.change_current_city(client, 7), NEW)
        self.assertEqual([method for method, _ in self.asked], ["GET", "POST", "GET"])

    def test_a_page_is_never_used_after_another_request(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page()), Answer("[]")])
        self.enter(client)
        client.session.get(URL)
        self.assertEqual(first_page.take(client), "")

    def test_a_page_is_used_once(self):
        turn(proxy_one_page=True)
        client = self.client([Answer(page())])
        self.enter(client)
        self.assertTrue(first_page.take(client))
        self.assertEqual(first_page.take(client), "")

    def test_requests_outside_the_game_do_not_count(self):
        session = StrictProxySession("")
        with patch("requests.Session.send", lambda *a, **k: Answer("")):
            session.get("https://example.com/")
            self.assertEqual(session.game_requests, 0)
            session.get(URL)
        self.assertEqual(session.game_requests, 1)


class ShipWaitTests(Base):
    def test_others_wait_for_the_ship_and_look_again_after_a_while(self):
        ship_wait.saw_none("ga", False, 600, now=1000)
        self.assertEqual(ship_wait.wait_for("ga", False, now=1030), (570, 30))
        self.assertEqual(ship_wait.wait_for("ga", True, now=1030), (0, 0))       # freighters are another port
        self.assertEqual(ship_wait.wait_for("gb", False, now=1030), (0, 0))      # and so is another character
        self.assertEqual(ship_wait.wait_for("ga", False, now=1000 + ship_wait.SEEN_SECONDS), (0, 0))

    def test_the_wait_has_a_ceiling_and_a_floor(self):
        ship_wait.saw_none("ga", False, 66463, now=0)
        self.assertEqual(ship_wait.wait_for("ga", False, now=10)[0], ship_wait.MAX_WAIT - 10)
        ship_wait.saw_none("ga", False, 1, now=0)
        self.assertEqual(ship_wait.wait_for("ga", False, now=100)[0], ship_wait.MIN_WAIT)

    def test_a_long_line_does_not_come_back_all_at_once(self):
        ship_wait.saw_none("ga", False, 600, now=0)
        waits = [ship_wait.wait_for("ga", False, now=0)[0] for _ in range(400)]
        self.assertEqual(waits[:7], [600] * 5 + [620, 640])                      # a short line waits as before
        self.assertEqual(waits[-1], 600 + ship_wait.MAX_APART)
        ship_wait.saw_none("ga", False, 600, now=100)                            # a new look: the line starts again
        self.assertEqual(ship_wait.wait_for("ga", False, now=100)[0], 600)

    def test_a_ship_seen_frees_everyone(self):
        ship_wait.saw_none("ga", False, 600)
        ship_wait.saw_ships("ga", False)
        self.assertEqual(ship_wait.wait_for("ga", False), (0, 0))


class SendTests(Base):
    """The runner itself: who opens the game and who waits."""

    def setUp(self):
        super().setUp()
        self.runner = SendResourcesRunner.__new__(SendResourcesRunner)
        self.runner.hub = MagicMock()
        self.runner.hub.get_transport_support.return_value = {"entries": []}
        self.lines = []
        self.runner.log = lambda _jid, _level, message: self.lines.append(message)
        self.runner.resolve_credentials = MagicMock(return_value={"server": "s78-br"})
        self.runner.get_or_login_game_client = MagicMock(return_value=MagicMock())
        self.runner.save_game_client = MagicMock()
        self.free = 0
        city = SimpleNamespace(city_id="1", city_name="Reidan", available_resources={"wood": 9000})
        self.prepare = MagicMock(side_effect=lambda *_a, **_k: SimpleNamespace(
            origin=city, destination=city, requested={"wood": 500}, total_requested=500, total_dispatched=0,
            free_transporters=self.free, effective_ship_capacity=500, ship_capacity=500, capacity_percent=100,
            eta={"queue_seconds": 0, "loading_seconds": 0, "travel_seconds": 60, "total_seconds": 60}))
        self.back = MagicMock(return_value={"wait_seconds": 900})
        for name, value in (("prepare_transport", self.prepare), ("estimate_next_ship_availability", self.back),
                            ("remember_route", MagicMock())):
            p = patch(f"runners.resources.{name}", value)
            p.start()
            self.addCleanup(p.stop)

    def send(self, **inputs):
        return self.runner._dispatch_transport({"job_id": "j", "account_id": "a", "game_account_id": "ga"},
                                               {"from_city": "1", "to_city": "2", "wood": 500, **inputs})

    def test_the_second_shipment_waits_without_opening_the_game(self):
        turn(proxy_shared_ships=True)
        first, second = self.send(), self.send()
        self.assertEqual([r.data["status"] for r in (first, second)], ["waiting_ships"] * 2)
        self.assertEqual((first.reschedule_seconds, self.runner.get_or_login_game_client.call_count, self.back.call_count), (900, 1, 1))
        self.assertTrue(880 <= second.reschedule_seconds <= 900)
        self.assertEqual(second.reschedule_inputs["wood"], 500)

    def test_off_every_shipment_looks(self):
        turn(proxy_shared_ships=False)
        self.send()
        self.send()
        self.assertEqual(self.runner.get_or_login_game_client.call_count, 2)

    def test_the_game_list_wins_over_the_chain_and_has_a_ceiling(self):
        turn(proxy_shared_ships=True)
        self.runner.hub.get_transport_support.return_value = {"entries": [
            {"monitor_mode": "arrival_check", "use_freighters": False, "scheduled_for": "2099-01-01T00:00:00+00:00"}]}
        self.assertEqual(self.send().reschedule_seconds, 900)
        ship_wait._empty.clear()
        self.back.return_value = {"wait_seconds": 66463}
        self.assertEqual(self.send().reschedule_seconds, ship_wait.MAX_WAIT)

    def test_a_failed_list_falls_back_to_the_chain(self):
        turn(proxy_shared_ships=True)
        self.back.side_effect = [RuntimeError("x"), {"wait_seconds": 300}]
        self.assertEqual(self.send().reschedule_seconds, 300)

    def test_a_raids_loot_always_looks_and_never_speaks_for_the_others(self):
        turn(proxy_shared_ships=True)
        self.send(max_ships=10)
        self.send()
        self.send(max_ships=10)
        self.assertEqual(self.runner.get_or_login_game_client.call_count, 3)

    def test_a_planned_route_goes_back_to_the_plan(self):
        turn(proxy_shared_ships=True)
        self.send()
        result = self.send(distribution_route=True)
        self.assertEqual((result.data["status"], result.data["free_ships"], result.reschedule_seconds), ("nothing_dispatchable", 0, 0))
        self.assertEqual(self.runner.get_or_login_game_client.call_count, 1)

    def test_no_resource_is_not_taken_for_no_ship(self):
        turn(proxy_shared_ships=True)
        self.free = 12
        self.send()
        self.send()
        self.assertEqual(self.runner.get_or_login_game_client.call_count, 2)


class ShortCityTests(Base):
    def setUp(self):
        super().setUp()
        self.city = {"id": "5", "name": "Duma", "endUpgradeTime": 0, "walkers": [1], "position": [
            {"building": "townHall", "level": 3}, {"building": "buildingGround land"}, {"building": "academy constructionSite"}]}
        self.header = {"currentResources": {"resource": 1000, "1": 50}, "maxResources": {"resource": 5000},
                       "branchOfficeResources": {"resource": 0}, "producedTradegood": "1", "resourceProduction": "0.5",
                       "tradegoodProduction": 0, "wineSpendings": 274, "maxActionPoints": 10}
        self.full = {"city": {**self.city, "walkers": []}, "stock": {"resource": 1003, "1": 50}, "capacity": {"resource": 5000},
                     "market": {"resource": 0}, "tradegood": 1, "resourceProduction": 1800.0, "tradegoodProduction": 0.0,
                     "wine": 274, "points": 10, "drawn": {0: {"is_busy": False, "is_empty": False},
                                                          1: {"is_busy": False, "is_empty": True}, 2: {"is_busy": True, "is_empty": False}}}

    def compare(self, text=None):
        text = text or json.dumps([["updateGlobalData", {"backgroundData": self.city, "headerData": self.header}]])
        comparison = short_city.ShortReadComparison(SimpleNamespace(
            session=SimpleNamespace(post=lambda *a, **k: Answer(text)), _server_url=URL, _action_request=CODE))
        comparison.read(5)
        comparison.check(5, self.full)
        return comparison.summary()

    def test_the_same_city_agrees(self):
        self.assertEqual(self.compare(), {"checked": 1, "different": 0, "fields": {}, "cities": []})

    def test_each_difference_is_named(self):
        self.header.update(wineSpendings=100, maxActionPoints=3)
        self.header["currentResources"]["resource"] = 5
        self.city["position"][2]["building"] = "academy"
        self.full["city"] = {**self.full["city"], "position": self.city["position"]}
        self.assertEqual(set(self.compare()["fields"]), {"vinho", "pontos", "estoque:resource", "obras"})

    def test_another_city_or_no_answer_is_a_difference_and_never_an_error(self):
        self.assertEqual(self.compare('[["updateGlobalData", {"backgroundData": {"id": "6"}}]]')["fields"], {"cidade": 1})
        self.assertEqual(self.compare("<html>")["fields"], {"resposta": 1})
        self.assertEqual(self.compare("[]")["cities"], ["Duma"])


if __name__ == "__main__":
    unittest.main()
