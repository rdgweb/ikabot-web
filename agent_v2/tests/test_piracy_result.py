"""N-458: how a raid ended, with the news screen the game sent on 31/12/2026."""
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from game_client.actions.piracy_result import PiracyResultAction, read_page

PAGE = (Path(__file__).parent / "fixtures" / "trade_advisor_raids.json").read_text(encoding="utf-8")
LANDED = int(datetime(2027, 1, 1, 0, 26, tzinfo=timezone.utc).timestamp())          # the game wrote 1:26


class Game:
    def __init__(self, *pages):
        self.pages, self.asked, self._server_url, self._action_request = list(pages), [], "https://game", "old"

    def _request(self, method, url, data=None, headers=None):
        self.asked.append(data)
        return SimpleNamespace(text=self.pages.pop(0))


def ask(game, town="9200", player="700", landed=LANDED):
    with patch("game_client.actions.piracy_result.time.sleep"):
        return PiracyResultAction(game).execute("101", town, player, landed)


class ResultTests(unittest.TestCase):
    def test_only_the_raids_are_taken_from_the_news(self):
        read = read_page(PAGE)
        self.assertEqual([(r["result"], r["points"], r["city_id"], r["avatar_id"]) for r in read["raids"]],
                         [("lost", 0, "9200", "700"), ("won", 23507, "9300", "800")])        # not the mission that came back
        self.assertEqual(read["offsets"], {"10": "99"})

    def test_the_raid_that_landed_then(self):
        game = Game(PAGE)
        self.assertEqual(ask(game), {"result": "lost", "points": 0})
        self.assertEqual((len(game.asked), game._action_request), (1, "0" * 32))
        landed = int(datetime(2026, 12, 31, 12, 46, tzinfo=timezone.utc).timestamp())
        self.assertEqual(ask(Game(PAGE), "9300", "800", landed), {"result": "won", "points": 23507})

    def test_a_victory_without_points_is_empty(self):
        for said in ("saqueaste 0  pontos", "não havia pontos"):
            page = PAGE.replace("saqueaste 23507  pontos", said)
            self.assertEqual([r["result"] for r in read_page(page)["raids"]], ["lost", "empty"])
        self.assertEqual(read_page(PAGE.replace("23507", "23.507"))["raids"][1]["points"], 23507)

    def test_an_older_raid_on_the_same_player_is_not_this_one(self):
        self.assertIsNone(ask(Game(PAGE), landed=LANDED + 12 * 3600))
        self.assertIsNone(ask(Game(PAGE), town="9999"))

    def test_the_next_pages_are_read_while_they_may_have_it(self):
        recent = PAGE.replace("31.12.2026 13:46", "01.01.2027 1:50").replace("avatarId=700", "avatarId=1")
        game = Game(recent, PAGE.replace("offset=10", "offset=20"))
        self.assertEqual(ask(game)["result"], "lost")
        self.assertEqual((game.asked[1]["offset"], game.asked[1]["lastRead"]), ("10", "99"))
        self.assertIsNone(ask(Game(recent, recent)))                                  # no link to a third page

    def test_another_answer_says_nothing(self):
        for page in ("", "<html>", "[]", json.dumps([["changeView", ["x", "y"]]])):
            self.assertIsNone(ask(Game(page)))


if __name__ == "__main__":
    unittest.main()
