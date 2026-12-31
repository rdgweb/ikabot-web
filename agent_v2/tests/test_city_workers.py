"""N-443: the workers lent to the settlers of a colony, and what the colony screen says is lacking."""
import unittest
from unittest import mock

import game_client.client  # noqa: F401 - loads the actions before the service (import order)
from game_client.actions.colonization import ColonizationPreviewAction
from game_client.exceptions import ActionError
from runners import resources
from services.city_workers import CityWorkers


class _Game:
    _server_url, _action_request = "https://x/index.php", "a"

    def __init__(self, workers=300, citizens=12):
        self.workers, self.citizens, self.sent = workers, citizens, []

    def _request(self, method, url, data=None, **kw):
        self.sent.append(data)
        if data.get("function") == "workerPlan":
            asked = int(data.get("rw", data.get("tw")))
            self.citizens, self.workers = self.citizens + self.workers - asked, asked
        slider = {"slider": {"max_value": 500, "ini_value": self.workers}}
        payload = [["updateGlobalData", {"actionRequest": "b", "headerData": {"currentResources": {"citizens": self.citizens}}}],
                   ["updateTemplateData", {"js_ResourceSlider": slider, "valueCitizens": self.citizens}]]
        return mock.Mock(json=lambda: payload)


class CityWorkersTests(unittest.TestCase):
    def city(self, game, tradegood="2"):
        with mock.patch.object(resources, "change_current_city"), \
             mock.patch.object(resources, "fetch_city_context", return_value={"island_id": "9", "tradegood_type": tradegood}):
            return CityWorkers(game, "101")

    def test_reads_and_sets_each_gathering(self):
        game = _Game()
        city = self.city(game)
        now = city.read("resource")
        self.assertEqual((now["current_workers"], now["citizens"]), (300, 12))
        city.set("resource", 272)
        self.assertEqual((game.sent[-1]["rw"], game.sent[-1]["cityId"], game.sent[-1]["islandId"]), (272, "101", "9"))
        self.assertEqual(city.read("resource")["citizens"], 40)
        city.set("tradegood", 5)
        self.assertEqual((game.sent[-1]["tw"], game.sent[-1]["pageType"]), (5, "2"))

    def test_a_luxury_good_not_known_is_left_alone(self):
        self.assertIsNone(self.city(_Game(), tradegood="").read("tradegood"))


class RefusalTests(unittest.TestCase):
    def test_the_refusal_says_what_can_be_waited_for(self):
        header = {"cityDropdownMenu": {"selectedCity": "city_101"}, "currentResources": {"citizens": 12}, "freeTransporters": 3}
        client = mock.Mock(_action_request="a", _server_url="https://x")
        client._request.return_value.json.return_value = [["updateGlobalData", {"headerData": header}]]
        with self.assertRaises(ActionError) as caught:
            ColonizationPreviewAction(client).execute(source_city_id=101, island_id=9, position=4)
        self.assertEqual((caught.exception.citizens, caught.exception.free_ships), (12, 3))
        header["cityDropdownMenu"]["selectedCity"] = "city_7"                 # another town: its citizens say nothing
        with self.assertRaises(ActionError) as caught:
            ColonizationPreviewAction(client).execute(source_city_id=101, island_id=9, position=4)
        self.assertEqual((caught.exception.citizens, caught.exception.free_ships), (None, 3))
