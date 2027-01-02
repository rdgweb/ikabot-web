"""N-481: a colony that is to be left loses its fortress at once. N-476: what the piracy of a round cost and gave."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings

from apps.game.models import AccountSnapshot
from apps.piracy import hunt, prize
from apps.piracy.balance import balance
from apps.piracy.models import PiracyColony, PiracyPrize, PiracyRaid
from apps.piracy.tests_n441 import ENDS
from apps.piracy.tests_n441_hunt import NOW, HuntBase
from apps.piracy.tests_n449 import PrizeBase


class RazeTests(HuntBase):
    def setUp(self):
        super().setUp()
        self.list(20, self.NEAR)
        self.colony = PiracyColony._base_manager.create(game_account=self.ga, status="leaving", avatar_id="999", player_name="Vasco", island_id="1",
                                                        position=4, x=77, y=75, known_towns=["101"], town_id="555", level=2, wanted_level=2)

    def does(self, **state):
        out = self.step(**state)
        return [o["do"] for o in out["orders"] if o["do"] in ("raze", "abandon")], bool(out["raid"])

    def test_the_fortress_goes_before_the_town_and_the_next_raid_waits_for_it(self):
        self.assertEqual(self.does(), (["abandon"], True))                     # an agent that does not know the order
        self.assertEqual(self.does(razes=True), (["raze", "abandon"], False))
        self.assertTrue(self.tell("razed", colony_id=str(self.colony.pk), level=1)["ok"])
        self.assertEqual(self.does(razes=True), (["raze", "abandon"], False))
        self.assertTrue(self.tell("razed", colony_id=str(self.colony.pk), level=0)["ok"])
        self.assertEqual(self.does(razes=True), (["abandon"], True))
        self.colony.refresh_from_db()
        self.assertEqual((self.colony.status, self.colony.level, self.colony.razed_at), ("leaving", 2, NOW))

    def test_also_while_a_raid_is_coming_and_the_town_cannot_be_left(self):
        ends = int((NOW + timedelta(minutes=40)).timestamp())
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(
            movements={"movement_details": [{"event_time": ends, "origin": {"cityId": 9}, "target": {"cityId": 555}}]})
        self.assertEqual(self.does(razes=True), (["raze"], False))

    def test_never_with_its_ship_out_nor_a_colony_that_stays(self):
        raid = PiracyRaid._base_manager.create(game_account=self.ga, colony=self.colony, status="sent", avatar_id="999", sent_at=NOW,
                                               lands_at=NOW + timedelta(minutes=10), back_at=NOW + timedelta(minutes=20))
        self.assertNotIn("raze", self.does(razes=True, ship_left=1200)[0])
        raid.delete()
        PiracyColony._base_manager.filter(pk=self.colony.pk).update(status="building")
        self.assertNotIn("raze", self.does(razes=True)[0])


@override_settings(AGENT_TOKEN="test-agent-token", AGENT_ALLOWED_IPS="")
class RaidComingTests(HuntBase):
    def test_the_notice_says_who_where_when_and_how_many_points(self):
        self.set(last_capture_points=104775)
        PiracyColony._base_manager.create(game_account=self.ga, status="ready", avatar_id="9", x=80, y=94, town_id="555", known_towns=["101"])
        event = {"event_id": "1", "mission": "Assalto (em curso)", "origin_player": "BRAnKA", "target_city": "Polis", "target_city_id": "555",
                 "time_left_human": "42min", "troops": 0, "fleet": 0}
        said = []
        with patch("apps.telegram.api.notify.notify", side_effect=lambda **k: said.append(k) or True):
            for more in ({}, {"target_city_id": "101", "target_city": "Casa"}, {"mission": "Roubar", "mission_class": "plunder"}):
                answer = self.client.post("/api/agent/notify/", json.dumps({
                    "event": "attack_alert", "game_account_id": str(self.ga.pk), "title": "t", "body": "b", "metadata": {**event, **more}}),
                    content_type="application/json", HTTP_X_AGENT_TOKEN="test-agent-token", HTTP_X_AGENT_NODE_ID=str(self.node.pk))
                self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(said[0]["title"], "Assalto pirata na colônia temporária")
        self.assertEqual(said[0]["body"], "BRAnKA vem assaltar Polis [80:94], a colônia temporária\nChega em 42min\nA conta tem 104.775 pontos de captura")
        self.assertEqual(said[1]["title"], "Assalto pirata em Casa")
        self.assertEqual((said[2]["title"], said[2]["body"]), ("t", "b"))


class BalanceTests(PrizeBase):
    NOW = ENDS - timedelta(hours=10)

    def setUp(self):
        super().setUp()
        self.ranked()
        start = ENDS - timedelta(days=3)
        for status, level, wanted in (("done", 2, 2), ("sailing", 0, 1), ("leaving", 4, 4), ("failed", 0, 2)):
            PiracyColony._base_manager.create(game_account=self.ga, avatar_id="5", status=status, level=level, wanted_level=wanted)
        PiracyColony._base_manager.update(created_at=start)
        for status, gained in (("won", 5000), ("won", 300), ("lost", 0), ("refused", None)):
            PiracyRaid._base_manager.create(game_account=self.ga, avatar_id="5", status=status, gained=gained, sent_at=start)

    def test_what_was_spent_and_what_the_round_gives(self):
        for _ in range(2):
            self.assertTrue(hunt.report(self.ga, {"what": "mission", "gold": 560, "points": 1131}, self.NOW)["ok"])
        found = balance(self.org, "s78-br", ENDS, now=self.NOW)
        row = found["rows"][0]
        wood, marble = 3050 + 1950 + 3050 + 1817 + 2737, 1000 + 400 + 1000 + 1017 + 1570
        self.assertEqual((row["colonies"], row["wood"], row["marble"], row["gold_out"], row["gold_in"], row["missions"]), (3, wood, marble, 27000, 1120, 2))
        self.assertEqual((row["won"], row["back"], row["points"]), (2, 3, 5300))
        self.assertEqual((row["prize"], row["net"]), (112100, 112100 - wood - marble))
        self.assertEqual((len(found["rows"]), found["net"], found["gold"], found["over"]), (1, row["net"], 1120 - 27000, False))

    def test_points_that_were_lost_take_the_prize_with_them(self):
        self.set(last_capture_points=40)
        self.assertIsNone(prize.forecast(self.ga, 40, self.NOW))
        row = balance(self.org, "s78-br", ENDS, now=self.NOW)["rows"][0]
        self.assertEqual((row["prize"], row["place"]), (0, 0))
        self.assertLess(row["net"], 0)

    def test_after_the_end_what_came_is_what_counts_also_without_the_notice(self):
        self.set(prize_athena=False)
        prize.tick(ENDS - timedelta(hours=1))
        row = PiracyPrize._base_manager.get()
        self.assertEqual((row.expected, row.told_at, self.told), ({"101": 4850, "102": 17570}, None, []))
        later = ENDS + timedelta(days=2)
        found = balance(self.org, "s78-br", ENDS + timedelta(days=21), chosen=ENDS.date().isoformat(), now=later)
        self.assertEqual((found["over"], found["received"], found["prize"], len(found["rounds"])), (True, False, 112100, 2))
        PiracyPrize._base_manager.update(received={"101": {"each": 5000, "exact": True}, "102": {"each": 18000, "exact": True}})
        found = balance(self.org, "s78-br", ENDS + timedelta(days=21), chosen=ENDS.date().isoformat(), now=later)
        self.assertEqual((found["received"], found["prize"]), (True, 115000))
        self.assertEqual(balance(self.org, "s78-br", ENDS + timedelta(days=21), now=later)["rows"], [])

    def test_the_page_shows_it(self):
        self.client.force_login(get_user_model().objects.get(username="dono"))
        with patch("django.utils.timezone.now", return_value=self.NOW):
            html = self.client.get("/intel/targets/?view=pirate").content.decode()
        self.assertIn("Balanço da rodada", html)
        self.assertIn("Saldo em recursos", html)


class BeatenTests(HuntBase):
    """N-483: who lost a fight does not go back with the same crew, or less."""

    def test_the_account_that_lost_needs_more_crew_than_it_had(self):
        self.list(19, (33, 28000, *self.NEAR[2:]))
        self.list(20, self.NEAR)
        raid = PiracyRaid._base_manager.create(game_account=self.ga, avatar_id="600", player_name="Vizinho", status="lost", beaten=True, crew=2500,
                                               points=28000, sent_at=NOW - timedelta(hours=8), back_at=NOW - timedelta(hours=7))
        colony = PiracyColony._base_manager.create(game_account=self.ga, status="ready", avatar_id="600", player_name="Vizinho", island_id="5000",
                                                   position=4, x=2, y=1, known_towns=["101"], town_id="555", level=2, wanted_level=2, ready_at=NOW)
        out = self.step(points=3000, crew=2400)
        self.assertEqual((out["raid"], [o["do"] for o in out["orders"] if o["do"] == "abandon"]), (None, ["abandon"]))
        PiracyColony._base_manager.filter(pk=colony.pk).update(status="ready")
        self.assertIsNone(self.step(points=3000, crew=3100)["raid"])                      # more than it had, but less than 25% more
        PiracyColony._base_manager.filter(pk=colony.pk).update(status="ready")
        self.assertEqual(self.step(points=3000, crew=3130)["raid"]["avatar_id"], "600")
        for hours, crew, least in ((6, 2600, 3900), (5, 2700, 4725), (4, 2800, 5600), (3, 2900, 5800)):       # +50%, +75%, +100% and no more than that
            PiracyRaid._base_manager.create(game_account=self.ga, avatar_id="600", player_name="Vizinho", status="lost", beaten=True, crew=crew,
                                            points=28000, sent_at=NOW - timedelta(hours=hours), back_at=NOW - timedelta(hours=hours - 1))
            self.assertEqual(hunt.Field(self.org, "s78-br", NOW).need("600", self.ga.pk), least)
        PiracyRaid._base_manager.create(game_account=self.ga, avatar_id="600", player_name="Vizinho", status="won", gained=10, crew=6000,
                                        points=28000, sent_at=NOW - timedelta(hours=2), back_at=NOW - timedelta(hours=1))
        self.assertLess(hunt.Field(self.org, "s78-br", NOW).need("600", self.ga.pk), 3800)                     # a victory starts it over
        PiracyRaid._base_manager.exclude(pk=raid.pk).delete()
        PiracyRaid._base_manager.filter(pk=raid.pk).update(beaten=False)   # it had already spent them: the tries count, not the crew
        PiracyColony._base_manager.filter(pk=colony.pk).update(status="ready")
        self.assertIsNotNone(self.step(points=3000, crew=2400)["raid"])
