"""N-441: the place each account keeps in the ranking and the special raid cycle, decided by the hub."""
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

from apps.diplomacy.tests_n412 import Base, friend
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs.models import Organization
from apps.piracy import hunt
from apps.piracy.models import PiracyColony, PiracyRaid
from apps.piracy.ranking import board, record
from apps.piracy.tests_n441 import ENDS, moment, reading
from apps.worldintel.models import PlayerMark, WorldDumpCity, WorldDumpIsland

NOW = moment(20, 17, 30)                       # half an hour after the list of the 20th
FORT = {"building": "pirateFortress", "level": 3}


class PlaceTests(Base):
    def test_the_accounts_spread_over_the_fifty_places(self):
        self.assertEqual([hunt.spread(n) for n in (0, 1, 2, 5, 7)], [[], [45], [35, 45], [5, 15, 25, 35, 45], [5, 15, 25, 35, 45, 55, 65]])
        for count in range(1, 6):
            seen = {p for g in hunt.spread(count) for p in range(g - hunt.WINDOW_UP, g + hunt.WINDOW_DOWN + 1)}
            self.assertEqual(len(seen), 10 * count)                       # nobody looks at what another one already sees

    def test_the_most_points_take_the_best_place_and_a_chosen_one_is_kept(self):
        def job(name, **inputs):
            return SimpleNamespace(name=name), {"place_control": True, **inputs}
        listed = [SimpleNamespace(player_name=n, score=p) for n, p in (("ana", 10), ("Bia", 900), ("Caio", 500))]
        jobs = {"a": job("Ana"), "b": job("Bia"), "c": job("Caio"), "off": (SimpleNamespace(name="Duda"), {})}
        self.assertEqual(hunt.goals(jobs, listed), {"b": 25, "c": 35, "a": 45})
        self.assertEqual(hunt.goals({"a": job("Ana"), "b": job("Bia", place_goal=45)}, listed), {"b": 45, "a": 35})

    def test_the_points_of_a_place_between_two_seen(self):
        steps = {10: 1000, 20: 500, 40: 100}
        self.assertEqual(hunt.score_at(steps, 20), 500)
        self.assertTrue(500 < hunt.score_at(steps, 15) < 1000)
        self.assertLess(hunt.score_at(steps, 60), 100)
        self.assertIsNone(hunt.score_at(steps, 5))
        # half the round gone: a tenth more until the next list
        self.assertEqual(hunt.wanted({20: 500}, 20, ENDS - timedelta(days=11), ENDS), 550)

    def test_only_what_is_above_the_place_becomes_crew(self):
        self.assertEqual(hunt.place_step(9000, None), ("climb", 0))
        self.assertEqual(hunt.place_step(9000, 20000), ("climb", 0))
        self.assertEqual(hunt.place_step(20100, 20000), ("there", 0))
        self.assertEqual(hunt.place_step(31000, 20000), ("above", 10000))
        self.assertEqual(hunt.place_step(9000, 300), ("above", 2000))         # never below what gives the bonus

    def test_the_settings_are_always_within_the_limits(self):
        chosen = hunt.options({"hunt_fortress_level": 9, "hunt_colonies": "x", "hunt_enabled": "on", "hunt_direct": "false"})
        self.assertEqual((chosen["hunt_fortress_level"], chosen["hunt_colonies"], chosen["hunt_enabled"], chosen["hunt_direct"]), (2, hunt.ALL_SLOTS, True, False))
        hours = hunt.options({k: 48 for k in ("hunt_new_hours", "hunt_steady_hours", "hunt_travel_hours")})
        self.assertEqual({hours[k] for k in ("hunt_new_hours", "hunt_steady_hours", "hunt_travel_hours")}, {48})
        self.assertFalse(hunt.options({})["place_control"] or hunt.options({})["hunt_enabled"])


class HuntBase(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.job = self.new_job(self.ga)
        # the account's fortress at [1:1], the player Heitor (501) at [86:88], Rival (777) in the same island
        self.towns(self.ga, palace=2)
        far = WorldDumpIsland.objects.create(dump=self.dump, island_id="5000", x=2, y=1, resource_type=1, city_count=1)
        WorldDumpCity.objects.create(dump=self.dump, island=far, position=3, game_city_id="9100", type="city", name="Perto",
                                     owner_id="600", owner_name="Vizinho")
        near = WorldDumpIsland.objects.create(dump=self.dump, island_id="4495", x=10, y=10, resource_type=1, city_count=1)
        WorldDumpCity.objects.create(dump=self.dump, island=near, position=1, game_city_id="9200", type="city", name="Longe",
                                     owner_id="700", owner_name="Tebas")
        WorldDumpCity.objects.create(dump=self.dump, island=near, position=5, game_city_id="", type="empty")

    def towns(self, ga, palace=0):
        AccountSnapshot._base_manager.filter(game_account=ga).update(cities=[
            {"id": 101, "name": "Casa", "x": 1, "y": 1, "buildings": [FORT, {"building": "palace", "level": palace}]}])

    def new_job(self, ga, **inputs):
        inputs = {"city_id": "101", "hunt_enabled": True, "hunt_direct": True, "hunt_colonies": 1, "hunt_min_points": 15000,
                  "hunt_new_hours": 2, "hunt_steady_hours": 12, "hunt_travel_hours": 12, **inputs}
        return Job._base_manager.bulk_create([Job(account=ga.account, game_account=ga, node=self.node, action_code=17, status="running",
                                                  inputs_json=json.dumps(inputs))])[0]

    def set(self, **inputs):
        self.job.inputs_json = json.dumps({**hunt.job_inputs(self.job), **inputs})
        self.job.save()

    def list(self, day, *players, minute=10):
        """players: (place, score, name, id, town, island)"""
        at = moment(day, 17, minute)
        data = reading(at, *players)
        for entry, player in zip(data["entries"], players):
            entry["target_island_id"] = player[5]
        record(self.ga, data)

    def step(self, now=NOW, ga=None, job=None, **state):
        state = {"points": 20000, "crew": 2500, "fortress_level": 3, "city_id": "101", **state}
        return hunt.step(ga or self.ga, job or self.job, state, now)

    def tell(self, what, now=NOW, **data):
        return hunt.report(self.ga, {"what": what, **data}, now)

    NEAR = (30, 30000, "Vizinho", 600, "9100", "5000")
    FAR = (31, 29000, "Tebas", 700, "9200", "4495")


class RaidTests(HuntBase):
    def test_off_by_default_and_nothing_is_touched(self):
        self.job.inputs_json = json.dumps({"city_id": "101"})
        self.list(20, self.NEAR)
        out = self.step()
        self.assertEqual((out["raid"], out["orders"], out["place"], out["convert"]), (None, [], None, 0))

    def test_the_raid_goes_right_after_the_list_and_not_later(self):
        self.list(20, self.NEAR)
        raid = self.step()["raid"]
        self.assertEqual((raid["avatar_id"], raid["source_city_id"], raid["colony_id"], raid["distance"]), ("600", "101", "", 1.0))
        self.assertIsNone(self.step(NOW + timedelta(hours=4))["raid"])        # seen once: by now it may have converted
        self.list(19, (33, 28000, *self.NEAR[2:]))
        self.assertEqual(self.step(NOW + timedelta(hours=4))["raid"]["reason"], "vem juntando")
        self.assertIsNone(self.step(NOW + timedelta(hours=13))["raid"])

    def test_who_is_never_raided(self):
        self.list(20, self.NEAR)
        self.assertIsNotNone(self.step()["raid"])
        for block in ("fell", "ally", "friend", "multi", "vacation", "low", "far"):
            with self.subTest(block):
                cache.clear()
                undo = lambda: None
                if block == "fell":
                    self.list(19, (20, 60000, *self.NEAR[2:]))
                    undo = lambda: hunt.PiracyRank._base_manager.filter(list_at__day=19).delete()
                elif block == "ally":
                    WorldDumpCity._base_manager.filter(owner_id="600").update(ally_tag="ABC")
                    mine = WorldDumpCity.objects.create(dump=self.dump, island=WorldDumpIsland.objects.get(island_id="5000"), position=9,
                                                        game_city_id="77", type="city", owner_id="1", owner_name="Aquiles", ally_tag="ABC")
                    undo = lambda: mine.delete()
                elif block == "friend":
                    self.befriend(friend(600, "Vizinho"))
                    undo = lambda: self.befriend()
                elif block == "multi":
                    mark = PlayerMark.objects.create(organization=self.org, server_id="s78-br", owner_id="600", owner_name="Vizinho", kind="multi")
                    undo = lambda: mark.delete()
                elif block == "vacation":
                    WorldDumpCity._base_manager.filter(owner_id="600").update(state="vacation")
                    undo = lambda: WorldDumpCity._base_manager.filter(owner_id="600").update(state="")
                elif block == "low":
                    self.set(hunt_min_points=40000)
                    undo = lambda: self.set(hunt_min_points=15000)
                state = {"fortress_level": 0} if block == "far" else {}
                self.assertIsNone(self.step(**state)["raid"])
                undo()
        cache.clear()
        self.assertIsNotNone(self.step()["raid"])

    def test_two_accounts_never_go_for_the_same_player(self):
        self.towns(self.other)
        job = self.new_job(self.other)
        self.list(20, self.NEAR)
        self.assertIsNotNone(self.step()["raid"])
        self.assertIsNone(self.step(ga=self.other, job=job)["raid"])
        self.assertIsNotNone(self.step()["raid"])                             # the first one still has it
        self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=1200, points_before=20000,
                  list_at=moment(20, 17).isoformat(), distance=1.0)
        cache.clear()
        self.assertIsNone(self.step(ga=self.other, job=job)["raid"])
        self.assertIsNone(self.step(NOW + timedelta(minutes=30))["raid"])     # once in each list

    def test_what_the_raid_brought_is_recorded(self):
        self.list(20, self.NEAR)
        self.tell("raid", sent=True, avatar_id="600", seconds=1200, legs=2, points_before=20000, converting=500, crew=2500, code=1)
        self.assertEqual(self.step(NOW + timedelta(minutes=5), ship_left=900)["raid"], None)
        self.assertEqual(PiracyRaid.objects.get().status, "sent")
        self.step(NOW + timedelta(minutes=25), points=49500)
        raid = PiracyRaid.objects.get()
        self.assertEqual((raid.status, raid.gained, raid.points_after, raid.code), ("won", 30000, 49500, 1))
        self.assertEqual((raid.lands_at - raid.sent_at).total_seconds(), 600)
        self.tell("raid", sent=True, avatar_id="600", seconds=1200, legs=2, points_before=20000)
        self.step(NOW + timedelta(hours=1))
        self.assertEqual(PiracyRaid.objects.latest("created_at").status, "lost")
        # a conversion that has not ended yet did not take its points
        self.tell("raid", sent=True, avatar_id="600", seconds=600, legs=2, points_before=20000, converting=5000)
        self.step(NOW + timedelta(minutes=30), points=20000, converting=5000)
        self.assertEqual(PiracyRaid.objects.latest("created_at").status, "lost")
        self.tell("raid", sent=False, avatar_id="600", message="recusado")
        self.assertEqual(PiracyRaid.objects.latest("created_at").status, "refused")

    def test_the_win_is_known_when_it_lands_and_the_ship_is_still_out(self):
        """N-445: the points come in at the landing; the way back takes as long again."""
        self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=3600, points_before=20000)      # only the way there
        raid = PiracyRaid.objects.get()
        self.assertEqual(((raid.lands_at - NOW).total_seconds(), (raid.back_at - NOW).total_seconds()), (3600, 7200))
        out = self.step(NOW + timedelta(minutes=30), ship_left=5400)
        self.assertEqual(out["wake_at"], int((NOW + timedelta(minutes=61)).timestamp()))
        self.step(NOW + timedelta(minutes=62), ship_left=3500)
        raid.refresh_from_db()
        self.assertEqual((raid.status, raid.gained), ("sent", None))           # no points yet: not empty before it is back
        self.list(20, self.NEAR)
        out = self.step(NOW + timedelta(minutes=63), ship_left=3400, points=43507)
        raid.refresh_from_db()
        self.assertEqual((raid.status, raid.gained, out["raid"], out["convert"]), ("won", 23507, None, 0))
        self.step(NOW + timedelta(minutes=125), points=43507)
        raid.refresh_from_db()
        self.assertEqual((raid.status, raid.gained, PiracyRaid.objects.count()), ("won", 23507, 1))

    def test_the_colony_waits_for_its_ship_after_the_win(self):
        colony = PiracyColony.objects.create(game_account=self.ga, status=PiracyColony.LEAVING, avatar_id="600", town_id="555", island_id="5000",
                                             position=4, known_towns=["101"])
        self.tell("raid", sent=True, colony_id=str(colony.pk), avatar_id="600", seconds=2400, legs=2, points_before=20000)
        self.assertEqual((PiracyRaid.objects.get().back_at - NOW).total_seconds(), 2400)
        self.assertEqual(self.step(NOW + timedelta(minutes=22), ship_left=1000, points=43507)["orders"], [])
        self.assertEqual(PiracyRaid.objects.get().status, "won")
        self.assertEqual([o["do"] for o in self.step(NOW + timedelta(minutes=41), points=43507)["orders"]], ["abandon"])

    def test_without_the_crew_it_converts_first_and_keeps_the_bonus(self):
        self.list(20, self.NEAR)
        out = self.step(crew=1500, points=20000)
        self.assertEqual((out["raid"], out["convert"], out["weak"]), (None, 3000, True))
        self.assertEqual(self.step(crew=1500, points=8000)["convert"], 1000)
        self.assertEqual(self.step(crew=1500, points=20000, converting=3000)["convert"], 0)
        self.assertEqual(self.step(crew=1500, points=20000, final_phase=True)["convert"], 0)

    def raid(self, status="lost", gained=0, **ago):
        return PiracyRaid._base_manager.create(game_account=self.ga, status=status, avatar_id="600", player_name="Vizinho", gained=gained,
                                               sent_at=NOW - timedelta(**ago))

    def test_a_player_that_brings_nothing_is_left_alone_for_some_days(self):
        self.list(20, self.NEAR)
        for days in (5, 4, 3):
            self.raid(days=days)
        self.assertEqual(self.step()["raid"]["avatar_id"], "600")             # three in a row: one more try
        last = self.raid(days=2)
        self.assertIsNone(self.step()["raid"])                               # the fourth: out for three days
        chosen = hunt.options({})
        self.assertEqual(hunt.resting(self.ga, chosen, 2500, NOW), [{"name": "Vizinho", "count": 4, "tries": 4, "until": NOW + timedelta(days=1), "need": 0}])
        cache.clear()
        self.set(hunt_rest_days=1)
        self.assertIsNotNone(self.step()["raid"])
        self.set(hunt_rest_days=3, hunt_tries=5)
        self.assertIsNotNone(self.step()["raid"])
        self.set(hunt_tries=4)
        last.status, last.gained = "won", 9000
        last.save()
        self.assertIsNotNone(self.step()["raid"])                            # the fourth brought points: it starts over
        self.assertEqual(hunt.resting(self.ga, chosen, 2500, NOW), [])
        self.raid(days=1)
        self.assertEqual(hunt.resting(self.ga, chosen, 2500, NOW)[0]["count"], 1)

    def test_a_fight_lost_tells_the_other_accounts_the_crew_to_have(self):
        other = self.other
        for day in (18, 19, 20):
            self.list(day, (30, 30000 + day, *self.NEAR[2:]))
        # another account lost with 3,000 and the player still had its points in the next list
        raid = PiracyRaid._base_manager.create(game_account=other, status="lost", avatar_id="600", player_name="Vizinho", points=30000, crew=3000,
                                               sent_at=NOW - timedelta(days=1))
        self.assertIsNone(self.step(crew=2999)["raid"])
        self.assertIsNone(self.step(crew=3000)["raid"])
        self.assertIsNone(self.step(crew=3500)["raid"])                       # N-483: stronger, but not a quarter more
        self.assertIsNotNone(self.step(crew=3800)["raid"])
        self.assertEqual(hunt.resting(self.ga, hunt.options({}), 2500, NOW)[0]["count"], 0)
        self.assertGreater(hunt.resting(self.ga, hunt.options({}), 2500, NOW)[0]["need"], 3000)      # the crews grow along the round
        cache.clear()
        raid.points = 40000                                                   # it had spent them before the ship came
        raid.save()
        self.assertIsNotNone(self.step(crew=2500)["raid"])
        self.assertEqual(hunt.resting(self.ga, hunt.options({}), 2500, NOW)[0]["count"], 1)           # and that counts for all
        raid.points = 30000
        raid.save()
        PiracyRaid._base_manager.create(game_account=other, status="won", gained=500, avatar_id="600", points=30000, crew=3000, sent_at=NOW - timedelta(hours=20))
        cache.clear()
        self.assertIsNotNone(self.step(crew=2500)["raid"])                    # beaten since: no longer that strong

    def test_a_defeat_and_a_victory_close_the_crew_of_the_player_in(self):
        def fight(ga, status, crew, hours):
            return PiracyRaid._base_manager.create(game_account=ga, status=status, gained=0, avatar_id="600", points=30000, crew=crew,
                                                   sent_at=NOW - timedelta(hours=hours))
        for day in (19, 20):
            self.list(day, (30, 30000 + day, *self.NEAR[2:]))                 # the same list twice would be the old one, not a new one
        def field():
            return hunt.Field(self.ga.account.organization, self.ga.server_id, NOW)
        self.assertEqual(field().guess("600"), {"more": 1400, "less": 0})     # only what the lists say
        fight(self.other, "lost", 3000, 6)
        self.assertAlmostEqual(field().guess("600")["more"], 3000, delta=150)  # a little more: the crews grow along the round
        fight(self.other, "won", 5000, 4)                                     # between the two
        guess = field().guess("600")
        self.assertAlmostEqual(guess["more"], 3000, delta=150)
        self.assertAlmostEqual(guess["less"], 5000, delta=250)
        self.assertIsNone(self.step(crew=2900)["raid"])                       # the victory of a stronger one does not help a weaker one
        self.assertIsNotNone(self.step(crew=3800)["raid"])
        fight(self.other, "lost", 6000, 2)                                    # it grew since
        self.assertAlmostEqual(field().guess("600")["more"], 6000, delta=300)
        self.assertEqual(field().guess("600")["less"], 0)

    def test_the_crew_that_the_lists_give_away(self):
        for day, score in ((17, 60000), (18, 40000), (19, 41000), (20, 42000)):
            self.list(day, (30, score, *self.NEAR[2:]))
        field = hunt.Field(self.ga.account.organization, self.ga.server_id, NOW)
        self.assertEqual(field.crew_of("600"), 1400 + 2000)
        self.assertIsNone(self.step(crew=3000)["raid"])
        self.assertIsNotNone(self.step(crew=3400)["raid"])

    def test_after_the_days_off_the_count_starts_over(self):
        raids = [PiracyRaid(status="lost", sent_at=NOW - timedelta(days=d)) for d in (9, 8, 7, 6)]
        chosen = hunt.options({})
        self.assertEqual(hunt.failures(raids, chosen, NOW), (0, None))
        self.assertEqual(hunt.failures(raids + [PiracyRaid(status="lost", sent_at=NOW - timedelta(days=1))], chosen, NOW), (1, None))

    def test_the_share_of_the_raid_that_becomes_crew(self):
        self.set(hunt_direct=False, hunt_convert=50, total_crew_converted=100)
        self.list(20, self.NEAR)
        self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=1200, points_before=20000)
        later = NOW + timedelta(minutes=25)
        with self.captureOnCommitCallbacks(execute=True), patch("apps.telegram.services.notifications.notify") as told:
            self.assertEqual(self.step(later, points=50000)["convert"], 15000)
        self.assertEqual((told.call_args.args, told.call_args.kwargs["title"]), (("piracy_cycle",), "Roubo de Vizinho: +30.000 pontos"))
        self.set(total_crew_converted=1100)                                  # 10,000 points became crew
        self.assertEqual(self.step(later, points=42000)["convert"], 5000)
        self.assertEqual(self.step(later, points=42000, converting=3000)["convert"], 0)
        self.assertEqual(self.step(later, points=42000, final_phase=True)["convert"], 0)
        self.set(total_crew_converted=1600)
        self.assertEqual(self.step(later, points=37000)["convert"], 0)
        # another one comes back with some of the first still to convert
        self.set(total_crew_converted=1500)
        self.tell("raid", later, sent=True, avatar_id="777", seconds=600, points_before=36000)
        self.assertEqual(self.step(later + timedelta(minutes=20), points=46000)["convert"], 6000)
        self.set(total_crew_converted=0)                                     # a new round
        self.assertEqual(self.step(later + timedelta(minutes=20), points=46000)["convert"], 0)

    def test_what_is_kept_of_the_raid_stays_above_the_place(self):
        self.set(hunt_direct=False, hunt_convert=0, place_control=True, place_goal=30)
        self.list(20, self.NEAR)
        surplus = self.step(points=60000)["convert"]
        self.assertGreater(surplus, 20000)
        self.raid("won", gained=20000, days=1)
        self.assertEqual(self.step(points=60000)["convert"], surplus - 20000)
        self.set(hunt_convert=100)
        self.assertEqual(self.step(points=60000)["convert"], surplus)

    def test_a_raid_that_came_back_empty_tells_how_many(self):
        self.list(20, self.NEAR)
        self.raid(days=1)
        self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=600, points_before=20000)
        with self.captureOnCommitCallbacks(execute=True), patch("apps.telegram.services.notifications.notify") as told:
            self.step(NOW + timedelta(minutes=30), points=20000)
        self.assertEqual((told.call_args.kwargs["title"], told.call_args.kwargs["body"]), ("Roubo de Vizinho não trouxe pontos", "2 de 4 sem resultado"))

    def test_the_game_tells_a_defeat_from_a_player_without_points(self):
        """N-458: told when the raid lands; the ship is still out for the colony and for the missions."""
        self.list(20, self.NEAR)
        landed, back = NOW + timedelta(minutes=12), NOW + timedelta(minutes=25)
        for result, title, beaten in (("lost", "Perdeu para Vizinho", True), ("empty", "Vizinho estava sem pontos", False)):
            PiracyRaid._base_manager.all().delete()
            self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=1200, points_before=20000, legs=2)
            with self.captureOnCommitCallbacks(execute=True), patch("apps.telegram.services.notifications.notify") as told:
                self.step(landed, points=20000, ship_left=480, raid={"avatar_id": "999", "result": result})       # of another player
                self.assertFalse(told.called)
            with self.captureOnCommitCallbacks(execute=True), patch("apps.telegram.services.notifications.notify") as told:
                out = self.step(landed, points=20000, ship_left=480, raid={"avatar_id": "600", "result": result, "points": 0})
                self.step(back, points=20000)
            self.assertEqual((told.call_count, told.call_args.kwargs["title"], told.call_args.kwargs["body"]), (1, title, "1 de 4 sem resultado"))
            raid = PiracyRaid._base_manager.get()
            self.assertEqual((raid.status, raid.beaten, hunt.fought(raid, []), out["convert"]), ("lost", beaten, beaten, 0))
            away = hunt.settle(self.ga, 20000, 480, landed)
            self.assertEqual(away, raid)
            field = hunt.Field(self.ga.account.organization, self.ga.server_id, NOW + timedelta(hours=1))
            self.assertEqual(field.between("600")[0] > 0, False)               # no crew was told
        raid.crew, raid.beaten = 3000, True
        raid.save()
        field = hunt.Field(self.ga.account.organization, self.ga.server_id, NOW + timedelta(hours=1))
        self.assertGreaterEqual(field.between("600")[0], 3000)
        raid.beaten = False
        raid.save()
        self.assertEqual(hunt.Field(self.ga.account.organization, self.ga.server_id, NOW + timedelta(hours=1)).between("600")[0], 0)

    def test_the_points_the_game_tells_close_a_victory(self):
        self.list(20, self.NEAR)
        self.tell("raid", sent=True, avatar_id="600", player_name="Vizinho", seconds=1200, points_before=20000, legs=2)
        self.step(NOW + timedelta(minutes=12), points=20000, ship_left=480, raid={"avatar_id": "600", "result": "won", "points": 8000})
        raid = PiracyRaid._base_manager.get()
        self.assertEqual((raid.status, raid.gained, raid.beaten), ("won", 8000, None))

    def test_the_towns_that_are_only_for_a_raid(self):
        from apps.piracy.models import PiracyColony

        for town, status in (("901", "building"), ("902", "done"), ("903", "failed"), ("", "sailing")):
            PiracyColony._base_manager.create(game_account=self.ga, status=status, town_id=town, avatar_id="600", x=1, y=1, position=3)
        self.assertEqual(hunt.temporary_towns(self.ga.pk), {"901", "902"})

    def test_the_ship_is_in_port_for_the_new_list(self):
        self.list(20, self.NEAR)
        self.assertEqual(self.step()["free_at"], int((moment(21, 17) + hunt.LIST_READY).timestamp()))
        self.set(hunt_direct=False)
        self.assertEqual(self.step()["free_at"], 0)

    def test_place_control_alone_converts_the_surplus(self):
        self.set(hunt_enabled=False, place_control=True)
        self.assertEqual(self.step()["place"], {"goal": 45, "want": None, "state": "climb"})     # no list yet: only gathers
        self.list(20, (45, 10000, "Alguem", 9, "", ""))
        out = self.step(points=30000)
        self.assertEqual((out["place"]["goal"], out["place"]["state"], out["raid"], out["hunt"]), (45, "above", None, False))
        self.assertTrue(15000 < out["convert"] < 20000)
        self.assertIsNone(self.step(points=30000, final_phase=True)["place"])


class ColonyTests(HuntBase):
    def found(self, **more):
        order = next(o for o in self.step()["orders"] if o["do"] == "found")
        spot = order["spots"][0]
        self.colony_id = self.tell("founding", **{**order, "island_id": spot["island_id"], "x": spot["x"], "y": spot["y"], "level": spot["level"],
                                                  "position": 5, "seconds": 3600, "known_towns": ["101"], **more})["colony_id"]
        return PiracyColony.objects.get(pk=self.colony_id)

    def test_from_the_order_to_the_abandonment(self):
        self.list(20, self.FAR)
        colony = self.found()
        self.assertEqual((colony.status, colony.wanted_level, colony.island_id, colony.known_towns), ("sailing", 2, "4495", ["101"]))
        out = self.step()
        self.assertEqual(out["orders"], [])                                      # the palace has no room for another one
        self.assertEqual(out["free_at"], int((colony.arrives_at + hunt.FORTRESS_TIME).timestamp()))
        later = NOW + timedelta(hours=1, minutes=1)
        self.assertEqual([o["do"] for o in self.step(later)["orders"]], ["look"])
        self.assertFalse(self.tell("founded", later, colony_id=self.colony_id, town_id="101")["ok"])       # a town of mine is never it
        self.assertTrue(self.tell("founded", later, colony_id=self.colony_id, town_id="555")["ok"])
        self.assertEqual([(o["do"], o["town_id"]) for o in self.step(later)["orders"]], [("fortress", "555")])
        self.tell("fortress", later, colony_id=self.colony_id, level=0, seconds=600)
        out = self.step(later)
        self.assertEqual((out["orders"], out["wake_at"]), ([], int(later.timestamp()) + 600))
        ready = later + timedelta(minutes=11)
        self.assertEqual(self.tell("fortress", ready, colony_id=self.colony_id, level=2)["status"], "ready")
        raid = self.step(ready)["raid"]
        self.assertEqual((raid["source_city_id"], raid["colony_id"], raid["target_city_id"]), ("555", self.colony_id, "9200"))
        self.tell("raid", ready, sent=True, seconds=600, points_before=20000, **raid)
        out = self.step(ready + timedelta(minutes=2), ship_left=480)
        self.assertEqual((out["raid"], out["orders"]), (None, []))               # never leaves with the raid still out
        done = ready + timedelta(minutes=11)
        out = self.step(done, points=49000)
        self.assertEqual([(o["do"], o["town_id"], o["known_towns"]) for o in out["orders"]], [("abandon", "555", ["101"])])
        self.assertEqual(self.step(done + timedelta(minutes=5), points=49000)["orders"][0]["do"], "abandon")
        self.tell("gone", done, colony_id=self.colony_id)
        self.assertEqual((PiracyColony.objects.get().status, PiracyRaid.objects.get().gained), ("done", 29000))

    def ready(self, at):
        self.found()
        self.tell("founded", at, colony_id=self.colony_id, town_id="555")
        self.tell("fortress", at, colony_id=self.colony_id, level=2)

    def test_one_mission_at_a_time_the_colony_waits_for_the_one_of_the_town(self):
        self.list(20, self.FAR)
        self.ready(NOW)
        out = self.step(ship_left=900)
        self.assertEqual((out["raid"], out["orders"]), (None, []))
        self.assertEqual(self.step()["raid"]["source_city_id"], "555")

    def test_out_of_sight_is_not_a_fall(self):
        self.list(20, self.FAR)
        at = moment(21, 17, 30)
        self.ready(at)
        self.list(21, (30, 40000, "Outro", 5, "", ""))
        raid = self.step(at)["raid"]
        self.assertEqual(raid["reason"], "saiu de vista, colônia já perto")
        self.tell("raid", at, sent=True, seconds=600, points_before=20000, **raid)
        cache.clear()
        out = self.step(at + timedelta(minutes=11))                               # once: what was known of it is over
        self.assertEqual((out["raid"], [o["do"] for o in out["orders"]]), (None, ["abandon"]))

    def test_a_fall_that_was_seen_changes_the_target_or_leaves(self):
        self.list(20, self.FAR)
        at = moment(21, 17, 30)
        self.ready(at)
        self.list(21, (90, 1000, *self.FAR[2:]))
        out = self.step(at)
        self.assertEqual((out["raid"], [o["do"] for o in out["orders"]]), (None, ["abandon"]))
        PiracyColony._base_manager.update(status="ready")
        isle = WorldDumpIsland.objects.get(island_id="4495")
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=2, game_city_id="9201", type="city", owner_id="701", owner_name="Vizinha")
        self.list(21, (31, 25000, "Vizinha", 701, "9201", "4495"))
        self.assertEqual(self.step(at)["raid"]["avatar_id"], "701")

    def test_weak_it_waits_for_the_crew(self):
        self.list(20, self.FAR)
        self.ready(NOW)
        self.assertEqual(self.step(crew=1000)["orders"], [])
        self.assertEqual([o["do"] for o in self.step(NOW + timedelta(hours=27), crew=1000)["orders"]], ["abandon"])

    def test_when_nobody_founds(self):
        self.list(20, self.FAR)
        def orders(**state):
            cache.clear()
            return [o["do"] for o in self.step(**state)["orders"]]
        self.assertEqual(orders(), ["found"])
        self.assertEqual(orders(crew=500, points=8000), [])                       # could never win
        self.assertEqual(orders(final_phase=True), ["found"])                   # the final phase raids too
        self.assertEqual(orders(final_phase=True, crew=1500, points=20000), [])                    # but converts nothing
        self.set(hunt_colonies=0)
        self.assertEqual(orders(), [])
        self.set(hunt_colonies=9)
        self.assertEqual(orders(), ["found"])
        self.set(hunt_travel_hours=1)
        self.assertEqual(orders(), [])
        self.set(hunt_travel_hours=12)
        self.towns(self.ga, palace=0)
        self.assertEqual(orders(), [])
        self.towns(self.ga, palace=2)
        self.tell("not_founded", avatar_id="700", message="sem vaga", scope="target")
        self.assertEqual(orders(), [])                                            # not that player again right after a refusal
        self.assertEqual(PiracyColony.objects.get().status, "failed")
        WorldDumpCity._base_manager.filter(type="empty").delete()
        PiracyColony._base_manager.all().delete()
        self.assertEqual(orders(), [])

    def test_two_colonies_for_two_players(self):
        self.set(hunt_colonies=2)
        self.list(20, self.FAR, (20, 60000, "Heitor", 501, "9001", "4494"))
        self.set(hunt_travel_hours=48)
        isle = WorldDumpIsland.objects.get(island_id="4494")
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=7, game_city_id="", type="empty")
        self.found()
        self.towns(self.ga, palace=3)
        order = next(o for o in self.step()["orders"] if o["do"] == "found")
        self.assertNotEqual(order["avatar_id"], PiracyColony.objects.get().avatar_id)

    def founds(self, now=NOW):
        out = self.step(now)
        return [o["avatar_id"] for o in out["orders"] if o["do"] == "found"], out["wake_at"]

    def test_the_closest_island_to_the_target_comes_first(self):
        """N-445: its own, then by the real distance: one at 1.4 and one at 2 ask for the same fortress but not the same trip."""
        self.list(20, self.FAR)
        self.set(hunt_fortress_level=2)
        for island_id, x, y in (("4401", 8, 10), ("4402", 11, 11)):            # 2 away, nearer to home; 1.4 away, farther from it
            isle = WorldDumpIsland.objects.create(dump=self.dump, island_id=island_id, x=x, y=y, resource_type=1, city_count=0)
            WorldDumpCity.objects.create(dump=self.dump, island=isle, position=2, game_city_id="", type="empty")
        beside = WorldDumpIsland.objects.create(dump=self.dump, island_id="4400", x=9, y=10, resource_type=1, city_count=0)
        WorldDumpCity.objects.create(dump=self.dump, island=beside, position=2, game_city_id="", type="empty")
        spots = lambda: [s["island_id"] for o in self.step()["orders"] if o["do"] == "found" for s in o["spots"]]
        self.assertEqual(spots()[:4], ["4495", "4400", "4402", "4401"])
        WorldDumpCity._base_manager.filter(island__island_id="4495", type="empty").delete()
        self.assertEqual(spots()[0], "4400")                                    # full: the one beside it

    def test_it_leaves_from_the_nearest_town_that_has_the_goods(self):
        """N-468: never from a town founded for a raid, and the trip that counts is the one from there."""
        self.list(20, self.FAR)
        full = {"wood": 9000, "marble": 9000}
        casa = {"id": 101, "name": "Casa", "x": 1, "y": 1, "buildings": [FORT, {"building": "palace", "level": 6}], "wood": 1316, "marble": 857}
        towns = [casa, {"id": 102, "name": "Perto", "x": 9, "y": 10, **full}, {"id": 103, "name": "Meio", "x": 6, "y": 10, **full},
                 {"id": 555, "name": "Polis", "x": 10, "y": 11, **full}]
        PiracyColony.objects.create(game_account=self.ga, status="ready", town_id="555", avatar_id="1", x=10, y=11, level=2, ready_at=NOW)
        self.set(hunt_colonies=9, hunt_travel_hours=1)

        def order(cities):
            cache.clear()
            AccountSnapshot._base_manager.filter(game_account=self.ga).update(cities=cities)
            return next((o for o in self.step()["orders"] if o["do"] == "found"), None)
        self.assertEqual([s["name"] for s in order(towns)["sources"]], ["Perto", "Meio"])
        self.assertIsNone(order(towns[:1]))                                      # from home it is more than an hour away
        towns[1]["marble"] = 10
        self.assertIsNone(order(towns))                                          # from Meio, 1.3 h
        self.set(hunt_travel_hours=12)
        self.assertEqual([s["name"] for s in order(towns)["sources"]], ["Meio"])
        towns[2]["wood"] = 0
        self.assertEqual([s["name"] for s in order(towns)["sources"]], ["Perto", "Meio", "Casa"])      # none has it: the agent looks

    def test_the_fortress_built_in_another_city(self):
        """N-467: the hub says where to look, leaves out the colonies of the raids and tells where the piracy goes on."""
        PiracyColony.objects.create(game_account=self.ga, status="ready", town_id="555", avatar_id="1", x=10, y=11, level=2, ready_at=NOW)
        answer = self.tell("fortress_lost", city_id="101")
        self.assertEqual((answer["ok"], answer["temporary"], answer["likely"]), (True, ["555"], ["101"]))
        for data, title, body in (({"city_id": "101", "level": 3}, "Fortaleza agora em Casa", "A pirataria segue por lá, no nível 3"),
                                  ({"city_id": ""}, "Pirataria parada: conta sem fortaleza", "Volta sozinha quando houver uma fortaleza dos piratas")):
            with patch("apps.telegram.services.notifications.notify") as notify, self.captureOnCommitCallbacks(execute=True):
                self.tell("fortress_at", **data)
            self.assertEqual((notify.call_args.kwargs["title"], notify.call_args.kwargs["body"]), (title, body))

    def test_a_loan_in_one_town_is_settled_before_another(self):
        lent = [{"resource": "resource", "before": 300, "taken": 25}]
        self.assertTrue(self.tell("borrow", city_id="101", items=lent)["ok"])
        self.assertFalse(self.tell("borrow", city_id="102", items=lent)["ok"])
        self.assertEqual(PiracyColony.objects.get().workers["city_id"], "101")

    def test_what_the_game_said_is_told_in_words(self):
        self.list(20, self.FAR)
        colony = self.found()
        with patch("apps.telegram.services.notifications.notify") as notify, self.captureOnCommitCallbacks(execute=True):
            self.tell("failed", colony_id=str(colony.pk), message="Server errors for action transportOperations&function=startColonization: "
                                                                  "['Não tens material de construção suficiente. ']")
        self.assertEqual(notify.call_args.kwargs["body"], "Não tens material de construção suficiente")

    def test_what_is_wrong_with_one_player_does_not_stop_the_next(self):
        self.list(20, self.FAR, (20, 60000, "Heitor", 501, "9001", "4494"))
        self.set(hunt_travel_hours=48)
        WorldDumpCity.objects.create(dump=self.dump, island=WorldDumpIsland.objects.get(island_id="4494"), position=7, game_city_id="", type="empty")
        first = self.founds()[0][0]
        self.tell("not_founded", avatar_id=first, message="sem vaga", scope="target")
        self.assertEqual(self.founds()[0], [{"700": "501", "501": "700"}[first]])
        PiracyColony._base_manager.update(arrives_at=NOW)                        # settlers that left and failed stop them all
        self.assertEqual(self.founds()[0], [])

    def test_looking_at_the_page_decides_nothing(self):
        """N-445: the card marked the colony without a target to be left, with its raid still out."""
        self.list(20, self.NEAR)
        self.set(hunt_direct=False, last_complete_crew_points=2500, last_capture_points=20000, last_fortress_level=3)
        colony = PiracyColony.objects.create(game_account=self.ga, status=PiracyColony.READY, avatar_id="999", town_id="555", island_id="4495",
                                             position=4, x=10, y=10, level=2, known_towns=["101"], ready_at=NOW)
        hunt.upcoming(self.ga, hunt.job_inputs(self.job), NOW)
        colony.refresh_from_db()
        self.assertEqual(colony.status, "ready")
        self.assertEqual([o["do"] for o in self.step()["orders"]][:1], ["abandon"])    # the job does decide it

    def _polis(self, **more):
        return PiracyColony.objects.create(**{**dict(game_account=self.ga, status=PiracyColony.READY, avatar_id="999", player_name="Outro", town_id="555",
                                                     island_id="1", position=4, x=40, y=40, level=2, known_towns=["101"], ready_at=NOW), **more})

    def test_one_without_a_target_leaves_with_the_ship_out_and_the_next_is_founded(self):
        """N-448: Vasco's colony, with nobody left in reach, held the slot until a raid that had left from the town was back."""
        self.list(20, self.FAR)
        self.set(hunt_direct=False)
        self.towns(self.ga, palace=1)
        snap = AccountSnapshot._base_manager.get(game_account=self.ga)
        snap.cities = [*snap.cities, {"id": 555, "name": "Polis", "x": 40, "y": 40, "buildings": []}]
        snap.save()
        old = self._polis()
        self.tell("raid", sent=True, avatar_id="999", seconds=20000, legs=2, points_before=20000)      # from the town, not from there
        self.assertEqual([(o["do"], o["town_id"]) for o in self.step(ship_left=9000)["orders"]], [("abandon", "555")])
        self.tell("gone", colony_id=str(old.pk))
        out = self.step(ship_left=9000)
        self.assertEqual(([(o["do"], o["avatar_id"]) for o in out["orders"]], out["raid"]), ([("found", "700")], None))

    def test_a_raid_asked_from_the_colony_that_left_from_the_town_does_not_hold_it(self):
        """The record said Polis, two islands away; the ship took three hours, so it had left from Duma."""
        self.list(20, self.FAR)
        self.set(hunt_direct=False)
        old = self._polis()
        for seconds, orders in ((2400, []), (22500, [("abandon", "555")])):
            PiracyRaid.objects.all().delete()
            self.tell("raid", sent=True, avatar_id="999", colony_id=str(old.pk), distance=2.0, seconds=seconds, legs=2, points_before=20000)
            self.assertEqual(PiracyRaid.objects.get().colony_id, old.pk)
            out = self.step(NOW + timedelta(minutes=1), ship_left=seconds - 60)
            self.assertEqual([(o["do"], o["town_id"]) for o in out["orders"] if o["do"] == "abandon"], orders)

    def test_one_leaves_while_another_raids_and_the_one_that_raids_waits_for_its_ship(self):
        self.list(20, self.FAR)
        self.set(hunt_direct=False)
        old = self._polis()
        base = self._polis(avatar_id="700", player_name="Tebas", town_id="556", island_id="4495", x=10, y=10)
        out = self.step()
        self.assertEqual((out["raid"]["source_city_id"], [(o["do"], o["town_id"]) for o in out["orders"]]), ("556", [("abandon", "555")]))
        self.tell("gone", colony_id=str(old.pk))
        self.tell("raid", sent=True, seconds=1200, legs=2, points_before=20000, **out["raid"])
        won = NOW + timedelta(minutes=11)
        self.assertEqual(self.step(won, ship_left=600, points=49000)["orders"], [])
        self.assertEqual((PiracyRaid.objects.get().status, PiracyColony.objects.get(pk=base.pk).status), ("won", "ready"))
        self.assertEqual([(o["do"], o["town_id"]) for o in self.step(NOW + timedelta(minutes=21), points=49000)["orders"]], [("abandon", "556")])

    def test_nothing_leaves_with_a_movement_of_that_town(self):
        self.list(20, self.FAR)
        self.set(hunt_direct=False)
        self._polis()
        comes = NOW + timedelta(minutes=30)
        def moves(at, **sides):
            AccountSnapshot._base_manager.filter(game_account=self.ga).update(movements={"movement_details": [
                {"is_own": True, "mission": "transport", "event_time": at.timestamp(), "origin": {"cityId": 101}, "target": {"cityId": 102}, **sides}]})
        for side in ("origin", "target"):
            moves(comes, **{side: {"name": "Polis", "cityId": 555}})
            out = self.step()
            self.assertEqual(([o["do"] for o in out["orders"] if o["do"] == "abandon"], out["wake_at"]), ([], int(comes.timestamp()) + 60))
        self.assertIn("abandon", [o["do"] for o in self.step(comes + timedelta(minutes=2))["orders"]])
        moves(comes, target={"name": "Polis", "cityId": 777})                      # the other Polis
        self.assertIn("abandon", [o["do"] for o in self.step()["orders"]])

    def test_the_ships_are_kept_until_the_colony_leaves(self):
        from apps.jobs.models import JobLog
        from apps.jobs.services.raid_ships import held_ships, recheck_waiting_colony

        self.list(20, self.FAR)
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(base_snapshot={"max_transporters": 60, "free_transporters": 2})
        now = timezone.now()
        waits = lambda at=now: self.tell("not_founded", at, avatar_id="700", player_name="Tebas", points=29000, scope="wait", ships=9,
                                         message="esperando 9 barcos mercantes livres")
        waits()
        self.assertEqual(self.founds(NOW), ([], int((now + hunt.WAIT_AGAIN).timestamp())))
        PiracyColony._base_manager.update(moved_at=now)
        self.assertEqual((held_ships(self.ga.pk)["held"], held_ships(self.ga.pk)["colony"]), (9, 9))
        self.set(last_complete_crew_points=2500, last_capture_points=20000, last_fortress_level=3)
        view = hunt.upcoming(self.ga, hunt.job_inputs(self.job), NOW)
        self.assertEqual((view["found"]["waiting"], view["found"]["kept"]), ("esperando 9 barcos mercantes livres", 9))
        # a fresh reading shows them home: the job goes now
        Job._base_manager.filter(pk=self.job.pk).update(status="scheduled", scheduled_for=now + timedelta(hours=5))
        recheck_waiting_colony(self.ga.pk, 30)                                  # said just now by the game: not yet
        PiracyColony._base_manager.update(moved_at=now - timedelta(minutes=20))
        recheck_waiting_colony(self.ga.pk, 8)
        self.assertGreater(Job.objects.get(pk=self.job.pk).scheduled_for, now + timedelta(hours=1))
        recheck_waiting_colony(self.ga.pk, 9)
        self.assertLess(Job.objects.get(pk=self.job.pk).scheduled_for, now + timedelta(minutes=1))
        self.assertEqual(JobLog.objects.filter(job=self.job).count(), 1)
        # nobody asks for them any more, or the fleet is smaller than that: none is kept
        PiracyColony._base_manager.update(moved_at=now - timedelta(hours=3))
        self.assertEqual(held_ships(self.ga.pk)["held"], 0)
        PiracyColony._base_manager.update(moved_at=now)
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(base_snapshot={"max_transporters": 5})
        self.assertEqual(held_ships(self.ga.pk)["held"], 0)
        # it leaves: the one that waited is the one at sea
        self.tell("founding", avatar_id="700", player_name="Tebas", island_id="4495", position=5, x=10, y=10, level=2, seconds=3600, known_towns=["101"])
        colony = PiracyColony.objects.get()
        self.assertEqual((colony.status, colony.ships, held_ships(self.ga.pk)["held"]), ("sailing", 0, 0))

    def test_the_ships_come_out_before_the_part_of_the_raids(self):
        from apps.jobs.services.raid_ships import ship_plan

        plan = ship_plan({"max_transporters": 60}, [{"target": "1", "ships_out": 0}], colony=9)
        self.assertEqual((plan["colony"], plan["reserve"], plan["share"]), (9, 6, 45))
        plan = ship_plan({"max_transporters": 60}, [{"target": "1", "ships_out": 0}])
        self.assertEqual((plan["colony"], plan["reserve"], plan["share"]), (0, 6, 54))

    def test_without_a_target_it_waits_no_more(self):
        self.list(20, self.FAR)
        self.tell("not_founded", avatar_id="700", scope="wait", ships=9)
        self.set(hunt_enabled=False)
        self.step()
        self.assertEqual(PiracyColony.objects.get().status, "done")

    def test_ships_coming_back_bring_the_next_try_forward(self):
        soon = NOW + timedelta(minutes=12)
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(movements={"movement_details": [
            {"is_own": True, "mission": "transport", "event_time": soon.timestamp()}, {"is_own": False, "mission": "transport", "event_time": NOW.timestamp() + 60}]})
        self.tell("not_founded", avatar_id="700", scope="wait", ships=9)
        self.assertEqual(PiracyColony.objects.get().next_at, soon + timedelta(minutes=1))
        self.tell("not_founded", avatar_id="700", scope="account", message="sem ouro")
        self.assertEqual(PiracyColony.objects.get().next_at, NOW + hunt.FOUND_AGAIN)

    def test_the_workers_lent_are_put_back(self):
        lent = lambda before, taken: [{"resource": "resource", "before": before, "taken": taken}]
        owed = lambda now: [(o["city_id"], o["items"]) for o in self.step(now)["orders"] if o["do"] == "workers"]
        self.list(20, self.FAR)
        self.assertTrue(self.tell("borrow", city_id="101", items=lent(300, 25))["ok"])
        self.assertEqual((owed(NOW), self.founds()[0]), ([], ["700"]))             # just taken: the settlers are about to leave
        self.tell("founding", avatar_id="700", player_name="Tebas", island_id="4495", position=5, x=10, y=10, level=2, seconds=36000, known_towns=["101"])
        self.assertEqual(owed(NOW), [])
        later = NOW + hunt.WORKERS_AGAIN
        self.assertEqual(owed(later), [("101", lent(300, 25))])
        first = PiracyColony.objects.get()
        self.tell("workers", later, colony_id=str(first.pk), items=lent(300, 15))
        self.assertEqual(owed(later), [])
        self.assertEqual(hunt.account_view(self.ga, hunt.job_inputs(self.job), later)["loans"], [{"name": self.ga.name, "count": 15}])
        # another colony before they are all back: one debt, up to what there was at first
        self.tell("borrow", later, city_id="101", items=lent(285, 40))
        first.refresh_from_db()
        other = PiracyColony.objects.exclude(pk=first.pk).get()
        self.assertEqual((first.workers_at, other.workers["items"]), (None, lent(300, 55)))
        # it did not leave: they go back at once, also with the cycle off
        self.set(hunt_enabled=False)
        self.assertEqual(owed(later + timedelta(minutes=1)), [("101", lent(300, 55))])
        self.tell("workers", later, colony_id=str(other.pk), items=[])
        self.assertEqual(owed(later + timedelta(days=1)), [])

    def test_the_slot_of_the_one_abandoned_serves_the_next_on_the_same_day(self):
        self.set(hunt_direct=False)
        self.list(20, self.FAR)
        self.towns(self.ga, palace=1)
        snap = AccountSnapshot._base_manager.get(game_account=self.ga)
        snap.cities = [*snap.cities, {"id": 555, "name": "Polis", "x": 9, "y": 9, "buildings": []}]
        snap.save()
        old = PiracyColony._base_manager.create(game_account=self.ga, status="leaving", avatar_id="999", player_name="Outro", town_id="555",
                                                known_towns=["101"], island_id="1", position=5)
        self.assertEqual([o["do"] for o in self.step()["orders"]], ["abandon"])
        self.tell("gone", colony_id=str(old.pk))                              # the towns were not read again yet
        self.assertEqual([(o["do"], o["avatar_id"]) for o in self.step()["orders"]], [("found", "700")])

    def test_one_that_never_showed_up_or_whose_fortress_stopped(self):
        self.list(20, self.FAR)
        self.found()
        self.step(NOW + timedelta(hours=14))
        self.assertEqual(PiracyColony.objects.get().status, "failed")
        PiracyColony._base_manager.update(status="sailing", closed_at=None)
        self.tell("founded", colony_id=self.colony_id, town_id="555")
        self.assertEqual(self.tell("fortress", colony_id=self.colony_id, level=0, message="falta madeira")["status"], "building")
        self.assertEqual(self.tell("fortress", NOW + timedelta(hours=4), colony_id=self.colony_id, level=0, message="falta madeira")["status"], "leaving")

    def test_turned_off_or_round_over_the_colonies_are_left(self):
        self.list(20, self.FAR)
        self.ready(NOW)
        self.assertEqual([o["do"] for o in self.step(ENDS + timedelta(minutes=5))["orders"]], ["abandon"])
        PiracyColony._base_manager.update(status="ready")
        self.set(hunt_enabled=False)
        self.assertEqual([o["do"] for o in self.step()["orders"]], ["abandon"])


class ApiTests(HuntBase):
    def test_the_agent_asks_and_reports(self):
        body = {"game_account_id": str(self.ga.pk), "job_id": str(self.job.pk)}
        response = self.api("/api/agent/piracy/step/", {**body, "state": {"points": 5}})
        self.assertEqual((response.status_code, response.json()["hunt"]), (200, True))
        response = self.api("/api/agent/piracy/step/", {**body, "report": {"what": "founding", "avatar_id": "700"}})
        self.assertTrue(response.json()["ok"])
        self.assertEqual(self.api("/api/agent/piracy/step/", {**body, "report": {"what": "gone", "colony_id": "x"}}).json()["ok"], False)
        other = self.new_node("outro")[1]
        for changed, key in (({}, other), ({"job_id": "x"}, None), ({"game_account_id": str(self.other.pk)}, None)):
            self.assertEqual(self.api("/api/agent/piracy/step/", {**body, **changed}, key=key).status_code, 404)


class PageTests(HuntBase):
    def test_the_job_form_keeps_the_settings(self):
        self.client.force_login(self.user)
        html = self.client.get("/jobs/new/form/", {"ga": str(self.ga.pk), "action": "17"}).content.decode()
        for name in [*hunt.DEFAULTS, "final_phase_convert_percent"]:
            self.assertEqual(html.count(f'name="{name}"'), 1, name)
        Job._base_manager.all().delete()
        self.client.post("/jobs/new/submit/", {
            "game_account": str(self.ga.pk), "action_code": "17", "city_id": "101", "mission_level": "3", "convert_mode": "all",
            "final_phase_enabled": "true", "final_phase_hours": "72", "final_phase_mission_level": "0", "final_phase_convert_percent": "50",
            "place_control": "true", "place_goal": "25", "hunt_enabled": "true", "hunt_direct": "false", "hunt_colonies": "9",
            "hunt_fortress_level": "2", "hunt_min_points": "20000", "hunt_crew": "0", "hunt_new_hours": "3", "hunt_steady_hours": "10",
            "hunt_travel_hours": "8", "hunt_convert": "0", "hunt_tries": "6", "hunt_rest_days": "5",
            "prize_athena": "true", "prize_hours": "8"})
        saved = hunt.job_inputs(Job._base_manager.get(action_code=17))
        self.assertEqual({k: saved[k] for k in hunt.DEFAULTS}, {
            "place_control": True, "place_goal": 25, "hunt_enabled": True, "hunt_direct": False, "hunt_colonies": 9, "hunt_fortress_level": 2,
            "hunt_min_points": 20000, "hunt_crew": 0, "hunt_new_hours": 3, "hunt_steady_hours": 10, "hunt_travel_hours": 8,
            "hunt_convert": 0, "hunt_tries": 6, "hunt_rest_days": 5, "prize_athena": True, "prize_hours": 8})
        self.assertEqual((saved["final_phase_enabled"], saved["final_phase_convert_percent"]), (True, 50))
        self.assertFalse([k for k in saved if "targeted" in k])

    def test_the_job_page_says_what_comes_next_and_what_it_waits_for(self):
        now = timezone.now()
        ends = now + timedelta(days=3, hours=20)
        entries = [{"place": p, "score": s, "player_name": n, "avatar_id": str(i), "target_city_id": c, "target_island_id": isle}
                   for p, s, n, i, c, isle in (self.NEAR, self.FAR)]
        record(self.ga, {"updated_at": int(now.timestamp()), "time_left": int((ends - now).total_seconds()), "entries": entries})
        # on a mission, and already in the final phase: neither hides the next steps
        self.set(hunt_new_hours=12, last_capture_points=12000, last_complete_crew_points=2000, last_fortress_level=3, piracy_final_phase_active=True,
                 last_state_updated_at=int(now.timestamp()), last_time_remaining=1200, hunt_steady_hours=48, hunt_travel_hours=48)
        view = hunt.account_view(self.ga, hunt.job_inputs(self.job), now)["next"]
        self.assertEqual((view["raid"]["player_name"], view["raid"]["waits"], view["found"]["player_name"]), ("Vizinho", True, "Tebas"))
        self.assertIsNone(cache.get(f"piracy441:aim:{self.org.pk}:s78-br:600"))   # nobody is kept by a page
        self.client.force_login(self.user)
        html = self.client.get(f"/jobs/{self.job.pk}/").content.decode()
        for text in ("Próximo roubo", "Vizinho", "espera a missão atual voltar", "Próxima colônia", "Tebas", "sai de Casa"):
            self.assertIn(text, html)
        for change, why in (({"last_complete_crew_points": 500}, "faltam 1300 de tripulação"), ({"hunt_min_points": 90000}, "ninguém da lista serve")):
            view = hunt.upcoming(self.ga, {**hunt.job_inputs(self.job), **change}, now)
            self.assertTrue(view["why"].startswith(why), view)

    def test_the_job_page_and_the_ranking_page_show_the_cycle(self):
        now = timezone.now()
        ends = now + timedelta(days=9, hours=20)
        entries = [{"place": p, "score": s, "player_name": n, "avatar_id": str(i), "target_city_id": c, "target_island_id": isle}
                   for p, s, n, i, c, isle in ((29, 31000, "Aquiles", 1, "101", "4495"), self.NEAR, self.FAR)]
        record(self.ga, {"updated_at": int(now.timestamp()), "time_left": int((ends - now).total_seconds()), "entries": entries})
        self.set(place_control=True, place_goal=30, last_capture_points=12000, last_complete_crew_points=2000)
        self.tell("founding", now, avatar_id="700", player_name="Tebas", x=10, y=10, level=1, seconds=3600, points=29000)
        self.tell("raid", now, sent=True, seconds=1200, avatar_id="600", player_name="Vizinho", target_island_id="5000", points=30000,
                  points_before=5000, distance=1, reason="vem juntando")
        PiracyRaid._base_manager.update(status="won", gained=14500)
        self.client.force_login(self.user)
        for url in (f"/jobs/{self.job.pk}/", "/intel/targets/?view=pirate"):
            with self.subTest(url):
                html = self.client.get(url).content.decode()
                for text in ("30º", "Tebas", "[10:10]", "chega em", "Vizinho", "[2:1]", "vem juntando", "+14.500", "Ciclo especial de roubo"):
                    self.assertIn(text, html)
        view = hunt.panel(self.org, "s78-br", board(self.org, "s78-br", self.dump), self.dump)
        self.assertEqual((view["covered"], view["won"], view["back"], view["gained"]), (10, 1, 1, 14500))
        # another organization sees none of it
        self.assertEqual(hunt.panel(Organization.objects.create(name="Outra", slug="outra"), "s78-br", {}, None)["count"], 0)
