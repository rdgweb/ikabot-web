"""N-441: the daily ranking of the capture points, put together from what each account reads."""
import json
from datetime import datetime, timedelta, timezone as utc
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.urls import reverse

from apps.diplomacy.tests_n412 import Base, friend
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs.models import Organization
from apps.piracy.models import PiracyRank
from apps.piracy.ranking import board, list_time, record
from apps.worldintel.models import PlayerMark, WorldDumpCity, WorldDumpIsland

ENDS = datetime(2027, 1, 3, 17, 0, tzinfo=utc.utc)


def moment(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=utc.utc)


def reading(at, *players):
    """players: (place, score, name, id[, town])"""
    return {"updated_at": int(at.timestamp()), "time_left": int((ENDS - at).total_seconds()) - 7,
            "entries": [{"place": p[0], "score": p[1], "player_name": p[2], "avatar_id": str(p[3]),
                         "target_city_id": str(p[4]) if len(p) > 4 else "", "target_island_id": "4494"} for p in players]}


class ReadingTests(Base):
    def test_the_list_of_the_day_comes_out_at_the_hour_the_round_ends(self):
        for at, listed in ((moment(30, 17, 12), moment(30, 17)), (moment(30, 16, 50), moment(29, 17)), (moment(31, 3), moment(30, 17))):
            left = int((ENDS - at).total_seconds()) - 9
            self.assertEqual(list_time(int(at.timestamp()), left), (listed, ENDS))
        self.assertIsNone(list_time(1000, 0))

    def test_the_accounts_put_the_list_together_and_a_repeated_reading_writes_nothing(self):
        at = moment(30, 18)
        self.assertEqual(record(self.ga, reading(at, (10, 900, "A", 1), (11, 800, "B", 2))), 2)
        self.assertEqual(record(self.other, reading(at, (11, 800, "B", 2), (12, 700, "C", 3))), 1)
        self.assertEqual(record(self.ga, reading(at + timedelta(hours=1), (10, 900, "A", 1), (11, 800, "B", 2))), 0)
        self.assertEqual(list(PiracyRank.objects.values_list("place", "player_name")), [(10, "A"), (11, "B"), (12, "C")])

    def test_the_old_list_still_shown_right_after_the_hour_is_not_the_new_one(self):
        record(self.ga, reading(moment(29, 18), (10, 900, "A", 1)))
        self.assertEqual(record(self.ga, reading(moment(30, 17, 3), (10, 900, "A", 1))), 0)
        self.assertEqual(record(self.ga, reading(moment(30, 17, 6), (9, 950, "A", 1))), 1)
        self.assertEqual(PiracyRank.objects.count(), 2)

    def test_the_last_day_keeps_the_newest_reading(self):
        last = ENDS - timedelta(hours=5)
        record(self.ga, reading(last, (10, 900, "A", 1)))
        self.assertEqual(record(self.other, reading(last + timedelta(hours=1), (8, 1200, "A", 1))), 1)
        self.assertEqual(record(self.ga, reading(last - timedelta(hours=1), (12, 500, "A", 1))), 0)
        self.assertEqual(PiracyRank.objects.get().score, 1200)

    def test_broken_or_empty_readings_are_left_out(self):
        for bad in ({}, {"updated_at": "x", "time_left": 5}, reading(moment(30, 18)), reading(moment(30, 18), (0, 5, "A", 1)),
                    reading(moment(30, 18), (400, 0, "A", 1)), {**reading(moment(30, 18)), "entries": ["x", None]}):
            self.assertEqual(record(self.ga, bad), 0)

    def test_the_agent_sends_it_with_the_snapshot_and_a_failure_does_not_stop_it(self):
        body = {"game_account_id": str(self.ga.pk), "patch": {"piracy_highscore": reading(moment(30, 18), (10, 900, "A", 1))}}
        self.assertEqual(self.api("/api/agent/snapshots/patch-base/", body, method="patch").status_code, 200)
        self.assertEqual(PiracyRank._base_manager.get().read_by, self.ga)
        with patch("apps.piracy.ranking.record", side_effect=RuntimeError):
            self.assertEqual(self.api("/api/agent/snapshots/patch-base/", body, method="patch").status_code, 200)

    def test_the_history_of_the_jobs_fills_it_once(self):
        data = reading(moment(28, 18), (10, 900, "A", 1))
        inputs = json.dumps({"piracy_highscore_entries": data["entries"], "piracy_highscore_updated_at": data["updated_at"],
                             "piracy_highscore_time_left": data["time_left"]})
        Job._base_manager.bulk_create([Job(account=self.account, game_account=self.ga, node=self.node, action_code=17, status="finished",
                                           inputs_json=i) for i in (inputs, json.dumps(inputs), "{}", "ruim")])
        for expected in ("1 leituras, 1 linhas", "1 leituras, 0 linhas"):
            out = StringIO()
            call_command("piracy_rank_backfill", stdout=out)
            self.assertIn(expected, out.getvalue())


class BoardTests(Base):
    def setUp(self):
        super().setUp()
        record(self.ga, reading(moment(28, 18), (20, 500, "Sumido", 31), (30, 400, "Rival", 777, 9002), (300, 5, "Longe", 32)))
        record(self.ga, reading(moment(29, 18), (24, 600, "Aquiles", 90)))
        record(self.ga, reading(moment(30, 18), (12, 900, "Aquiles", 90), (13, 800, "Rival", 777, 9002), (15, 700, "Heitor", 501, 9001)))

    def lines(self, **kwargs):
        found = board(self.org, "s78-br", self.dump, **kwargs)
        return found, {i["name"]: i for i in found["lines"] if "name" in i}

    def test_who_climbed_who_is_mine_and_what_is_out_of_sight(self):
        found, who = self.lines()
        self.assertEqual((who["Aquiles"]["who"], who["Aquiles"]["gain"], who["Aquiles"]["climb"], who["Aquiles"]["stale"]), ("mine", 300, 12, False))
        self.assertEqual((who["Rival"]["who"], who["Rival"]["gain"], who["Rival"]["stale"]), ("", 400, True))
        self.assertIsNone(who["Heitor"]["last"])
        self.assertEqual([i for i in found["lines"] if "gap_from" in i], [{"gap_from": 14, "gap_to": 14}])
        self.assertEqual(found["seen"], 3)
        # missing from the list is not a fall: it is shown apart, with the last place seen
        self.assertEqual([(i["name"], i["place"]) for i in found["lost"]], [("Sumido", 20)])

    def test_an_earlier_day_does_not_know_what_came_after(self):
        found, who = self.lines(day="2026-12-28")
        self.assertEqual(set(who), {"Sumido", "Rival", "Longe"})
        self.assertFalse(found["latest"])
        self.assertIsNone(who["Rival"]["last"])

    def test_reach_by_fortress_level_or_by_a_colony(self):
        _, who = self.lines()
        self.assertEqual((who["Rival"]["reach"], who["Rival"]["colony"]), ([], 0))
        near = WorldDumpIsland.objects.create(dump=self.dump, island_id="1", x=87, y=89, resource_type=1)
        WorldDumpCity.objects.create(dump=self.dump, island=near, position=4, type="buildplace")
        from django.core.cache import cache
        cache.clear()
        self.assertEqual(self.lines()[1]["Rival"]["colony"], 2)
        for level, reach in ((4, 0), (5, 1)):
            AccountSnapshot.objects.filter(game_account=self.ga).update(cities=[
                {"id": 101, "name": "Porto", "x": 83, "y": 84, "buildings": [{"building": "pirateFortress", "level": level}]}])
            self.assertEqual(len(self.lines()[1]["Rival"]["reach"]), reach)
        self.assertEqual(self.lines()[1]["Rival"]["colony"], 0)

    def test_friends_allies_and_multis_are_not_targets(self):
        self.befriend(friend(501, "Heitor"))
        island = WorldDumpIsland.objects.get(dump=self.dump)
        WorldDumpCity.objects.create(dump=self.dump, island=island, position=7, type="city", owner_name="Aquiles", ally_tag="VIP")
        WorldDumpCity.objects.filter(owner_name="Rival").update(ally_tag="VIP")
        found, who = self.lines()
        self.assertEqual((who["Heitor"]["who"], who["Rival"]["who"]), ("friend", "ally"))
        self.assertEqual((found["totals"]["reach"], found["totals"]["colony"]), (0, 0))
        PlayerMark.objects.create(organization=self.org, server_id="s78-br", kind="multi", owner_id="777", owner_name="Rival")
        self.assertEqual(self.lines()[1]["Rival"]["who"], "multi")

    def test_a_new_round_starts_from_zero_and_other_organizations_see_nothing(self):
        PiracyRank.objects.create(organization=self.org, server_id="s78-br", list_at=ENDS + timedelta(days=1), round_ends=ENDS + timedelta(days=21),
                                  avatar_id="777", player_name="Rival", place=3, score=50, read_at=ENDS + timedelta(days=1))
        found, who = self.lines()
        self.assertEqual((len(found["lists"]), set(who), found["lost"]), (1, {"Rival"}, []))
        self.assertIsNone(who["Rival"]["last"])
        self.assertEqual(board(Organization.objects.create(name="Outra", slug="outra"), "s78-br", self.dump), {})

    def test_the_page(self):
        url = reverse("worldintel:targets") + f"?view=pirate&dump={self.dump.pk}"
        page = self.client.get(url)
        self.assertContains(page, "3 dos 50 primeiros à vista")
        self.assertContains(page, "14º fora de vista")
        self.assertContains(page, "Saíram de vista")
        self.assertNotContains(page, "{{")
        self.assertEqual(self.client.get(url + "&day=lixo").status_code, 200)
        PiracyRank.objects.all().delete()
        self.assertContains(self.client.get(url), "Nenhuma lista lida ainda.")
