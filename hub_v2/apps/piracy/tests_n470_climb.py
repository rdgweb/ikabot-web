"""N-470: the towns of a marked player where the map shows a fortress, and a colony that goes up to the level that reaches."""
from datetime import timedelta

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from apps.game.models import AccountSnapshot
from apps.jobs.services.log_format import LogContext
from apps.jobs.services.log_lines.engine import tell
from apps.jobs.services.raid_ships import colony_ships
from apps.piracy import hunt
from apps.piracy.models import PiracyColony, PiracyRaid
from apps.piracy.tests_n441_hunt import NOW
from apps.piracy.tests_n469_marked import MarkedTests as Base
from apps.worldintel.models import WorldDump, WorldDumpCity, WorldDumpIsland


class ClimbTests(Base):
    """Tebas (700) is listed in [10:10]; the map shows more of its towns."""

    def setUp(self):
        super().setUp()
        self.mark.delete()
        self.mark = self.marks("Tebas", "700")
        self.near_isle = WorldDumpIsland.objects.get(dump=self.dump, island_id="4495")

    def town(self, city, x, y, room=0, level=30, owner=("700", "Tebas"), mark=2, dump=None):
        """A town of the player, with a place for a colony `room` islands to the right (None: no place)."""
        dump = dump or self.dump
        isle = WorldDumpIsland.objects.create(dump=dump, island_id=f"i{city}", x=x, y=y, resource_type=1, city_count=1)
        WorldDumpCity.objects.create(dump=dump, island=isle, position=1, game_city_id=city, type="city", name=f"Forte {city}", level=level,
                                     owner_id=owner[0], owner_name=owner[1], actions_json={"piracy_raid": mark} if mark else [])
        if room is not None:
            free = isle if not room else WorldDumpIsland.objects.create(dump=dump, island_id=f"f{city}", x=x + room, y=y, resource_type=1, city_count=0)
            WorldDumpCity.objects.create(dump=dump, island=free, position=7, game_city_id="", type="empty")
        return isle

    def no_room_at_home(self):
        WorldDumpCity.objects.filter(dump=self.dump, type="empty").delete()

    def test_the_town_that_asks_for_the_lowest_level_is_the_one(self):
        self.lists(self.FAR)
        self.no_room_at_home()
        self.town("71", 20, 20, room=4)
        self.town("72", 30, 20, room=3)
        order = self.found()
        self.assertEqual((order["target_city_id"], order["points"], order["check_mark"]), ("72", 29000, True))
        self.assertEqual([(s["island_id"], s["level"]) for s in order["spots"]], [("f72", 3)])
        self.town("73", 12, 12, room=3)                                                 # as low, and nearer to the account
        self.assertEqual(self.found()["target_city_id"], "73")

    def test_the_listed_town_comes_first_when_it_asks_for_no_more(self):
        self.lists(self.FAR)
        self.town("71", 20, 20, room=1)
        self.assertEqual((self.found()["target_city_id"], self.found()["spots"][0]["level"]), ("9200", 2))

    def test_a_town_made_to_raid_is_never_the_one(self):
        self.lists(self.FAR)
        WorldDumpCity.objects.filter(game_city_id="9200").update(level=1)
        self.assertIsNone(self.found())
        card = self.card(name="Tebas")
        self.assertEqual((card["mobile"], card["tone"], card["climb"]), (True, "off", None))
        self.town("71", 20, 20, room=3)
        self.assertEqual(self.found()["target_city_id"], "71")
        self.assertEqual((self.card(name="Tebas")["mobile"], self.card(name="Tebas")["town"]), (False, "Forte 71"))
        self.mark.delete()                                                              # only for who is marked
        self.assertEqual(self.found()["target_city_id"], "9200")

    def test_the_limit_is_four_until_the_target_has_its_own(self):
        self.lists(self.FAR)
        self.no_room_at_home()
        self.town("71", 20, 20, room=6)
        self.assertIsNone(self.found())
        self.assertEqual(self.card(name="Tebas")["room"]["level"], 6)
        self.rule(hunt_fortress_level=6)
        self.assertEqual(self.found()["spots"][0]["level"], 6)
        self.assertEqual(len(self.card(name="Tebas")["climb"]["steps"]), 6)
        self.rule(hunt_fortress_level=2)
        self.assertIsNone(self.found())
        self.mark.delete()
        self.assertIsNone(self.found())

    def test_who_is_out_of_the_list_is_found_by_the_map(self):
        self.lists(self.NEAR)
        self.set(hunt_direct=False)
        self.town("71", 20, 20, room=2)
        order = self.found()
        self.assertEqual((order["player_name"], order["target_city_id"], order["points"]), ("Tebas", "71", 0))
        card = self.card(name="Tebas")
        self.assertEqual((card["unseen"], card["listed"], card["tone"]), (True, False, "ok"))
        self.assertIn("lendo a ilha antes", card["why"])

    def test_who_has_just_converted_is_left_alone_wherever_it_is(self):
        self.list(19, (20, 60000, *self.FAR[2:]))
        self.list(20, self.FAR)
        self.town("71", 20, 20, room=1)
        self.assertIsNone(self.found())

    def test_the_mark_counts_from_an_older_map_while_the_town_is_still_there(self):
        self.lists(self.NEAR)
        self.set(hunt_direct=False)
        old = WorldDump.objects.create(account=self.dump.account, game_account=self.dump.game_account, status="complete",
                                       captured_at=self.dump.captured_at - timedelta(days=9))
        self.town("71", 20, 20, room=None, dump=old)
        self.assertIsNone(self.found())                                                 # not in the newest map: it is gone
        self.town("71", 20, 20, room=2, mark=0)
        self.assertEqual(self.found()["target_city_id"], "71")
        WorldDumpCity.objects.filter(dump=self.dump, game_city_id="71").update(owner_id="800", owner_name="Outro")
        self.assertIsNone(self.found())

    def test_a_fortress_that_was_not_there_gives_way_to_the_next_town(self):
        self.lists(self.FAR)
        self.no_room_at_home()
        self.town("71", 20, 20, room=1)
        self.town("72", 30, 20, room=3)
        order = self.found()
        self.assertEqual(order["target_city_id"], "71")
        self.tell("not_founded", now=timezone.now(), avatar_id="700", player_name="Tebas", target_city_id="71", scope="target", gone=True,
                  message="a fortaleza não está mais lá")
        self.assertEqual(self.found()["target_city_id"], "72")
        PiracyColony.objects.update(closed_at=NOW - timedelta(days=2))
        self.assertEqual(self.found()["target_city_id"], "72")                          # until the map shows it again
        WorldDumpIsland.objects.filter(island_id="i71").update(refreshed_at=timezone.now() + timedelta(hours=1))
        self.assertEqual(self.found()["target_city_id"], "71")

    def test_the_second_trip_and_the_works_have_to_fit_in_the_round(self):
        self.lists(self.FAR)
        self.no_room_at_home()
        self.town("71", 20, 20, room=4)
        ends = hunt.Field(self.org, "s78-br", NOW).ends
        self.assertEqual(hunt.climb_time(2, 9), timedelta())
        self.assertEqual(hunt.climb_time(4, 9), timedelta(hours=9, minutes=49))
        PiracyColony.objects.all().delete()
        hunt.PiracyRank._base_manager.filter(list_at__day=20).update(round_ends=ends)
        for before_end, goes in ((30, True), (15, False)):
            now = ends - timedelta(hours=before_end)
            hunt.PiracyRank._base_manager.filter(list_at__day=20).update(list_at=now - timedelta(hours=1), read_at=now)
            field = hunt.Field(self.org, "s78-br", now)
            found = hunt.pick_colony(field, self.ga, hunt.options(hunt.job_inputs(self.job)), (1, 1), 3, [{"x": 1, "y": 1}])
            self.assertEqual(bool(found), goes)
            hunt.PiracyRank._base_manager.filter(list_at=now - timedelta(hours=1)).update(list_at=NOW.replace(day=20, hour=17, minute=0))

    def colony(self, **values):
        values = {"status": "building", "town_id": "555", "known_towns": ["101"], "avatar_id": "700", "player_name": "Tebas", "x": 24, "y": 20,
                  "wanted_level": 4, "level": 2, "target_city_id": "71", "target_island_id": "i71", **values}
        return PiracyColony.objects.create(game_account=self.ga, **values)

    def test_the_order_to_raise_says_where_the_goods_come_from(self):
        self.lists(self.FAR)
        town = {"x": 20, "y": 20, "wood": 90000, "marble": 90000, "buildings": []}
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(cities=[
            {"id": 101, "name": "Casa", "x": 1, "y": 1, "wood": 90000, "marble": 90000, "buildings": []},
            {"id": 102, "name": "Pobre", **town, "wood": 10}, {"id": 103, "name": "Perto", **town}, {"id": 555, "name": "Polis", **town}])
        colony = self.colony()
        order = next(o for o in self.step()["orders"] if o["do"] == "fortress")
        self.assertEqual([s["name"] for s in order["sources"]], ["Perto", "Casa", "Pobre"])
        self.assertEqual((order["level"], sorted(order["costs"]), order["target_city_id"], order["supply_until"]), (4, ["3", "4"], "71", 0))
        colony.wanted_level = 2
        colony.save()
        self.assertNotIn("costs", next(o for o in self.step()["orders"] if o["do"] == "fortress"))

    def test_the_goods_sent_are_kept_for_the_card(self):
        self.lists(self.FAR)
        self.town("71", 20, 20, room=4)
        colony = self.colony()
        now = timezone.now()
        self.tell("fortress", now=now, colony_id=str(colony.pk), level=2, seconds=36000, supply={"wood": 4600, "marble": 2600, "seconds": 36000})
        colony.refresh_from_db()
        self.assertEqual((colony.status, colony.supply["wood"], colony.next_at), ("building", 4600, now + timedelta(hours=10)))
        climb = self.card(name="Tebas")["climb"]
        self.assertEqual((climb["title"], climb["wood"], [s["state"] for s in climb["steps"]]), ("Nível 2 de 4", 4600, ["ok", "ok", "now", ""]))
        self.assertTrue(climb["note"].startswith("recursos a caminho, chegam "))

    def test_waiting_for_ships_keeps_them_and_does_not_last_for_ever(self):
        colony, now = self.colony(moved_at=timezone.now()), timezone.now()
        self.tell("fortress", now=now, colony_id=str(colony.pk), level=2, seconds=1800, waiting=True, ships=15, message="esperando 15 barcos mercantes livres")
        colony.refresh_from_db()
        self.assertEqual((colony.status, colony.ships, colony_ships([self.ga.pk])), ("building", 15, {str(self.ga.pk): 15}))
        self.tell("fortress", now=now + timedelta(hours=20), colony_id=str(colony.pk), level=2, seconds=1800, waiting=True)
        colony.refresh_from_db()
        self.assertEqual((colony.status, colony.ships), ("building", 0))
        self.tell("fortress", now=now + timedelta(hours=25), colony_id=str(colony.pk), level=2, seconds=1800, waiting=True)
        colony.refresh_from_db()
        self.assertEqual(colony.status, "ready")

    def test_giving_up_ends_the_works_at_once(self):
        colony = self.colony()
        self.tell("fortress", now=timezone.now(), colony_id=str(colony.pk), level=2, give_up=True, gone=True, message="a fortaleza não está mais lá")
        colony.refresh_from_db()
        self.assertEqual((colony.status, bool(colony.gone_at)), ("ready", True))

    def test_the_colony_takes_the_name_chosen_for_the_target(self):
        self.lists(self.FAR)
        names = lambda: [o["name"] for o in self.step()["orders"] if o["do"] == "name"]
        colony = self.colony(wanted_level=2, level=1)
        self.assertEqual(names(), [])                                                   # the others keep the one they are born with
        self.rule(town_name="Avisei")
        self.assertEqual(names(), ["Avisei"])
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(cities=[{"id": 101, "name": "Casa", "x": 1, "y": 1}, {"id": 555, "name": "Polis"}])
        self.tell("named", now=timezone.now(), colony_id=str(colony.pk), name="Avisei", done=True)
        self.assertEqual([c["name"] for c in AccountSnapshot._base_manager.get(game_account=self.ga).cities], ["Casa", "Avisei"])
        self.assertEqual(names(), [])
        self.rule(town_name="De novo")                                                  # changed with the colony there
        self.assertEqual(names(), ["De novo"])
        PiracyColony.objects.update(avatar_id="600", player_name="Vizinho")
        self.assertEqual(names(), [])

    def test_the_reason_and_the_name_are_saved_in_the_card(self):
        self.lists(self.FAR)
        url = reverse("worldintel:pirate-accounts", args=[self.mark.pk])
        answer = self.client.post(url, {"note": "  Veio me roubar\nem 01/01 <b>", "town_name": ' Avisei "sempre" mesmo '})
        self.assertContains(answer, "Veio me roubar em 01/01 &lt;b&gt;")
        self.mark.refresh_from_db()
        self.assertEqual((self.mark.note, self.mark.rules), ("Veio me roubar em 01/01 <b>", {"town_name": "Avisei sempre m"}))
        self.client.post(url, {"hunt_crew": "2.000"})                                   # without the field the reason stays
        self.mark.refresh_from_db()
        self.assertEqual((self.mark.note, self.mark.rules), ("Veio me roubar em 01/01 <b>", {"hunt_crew": 2000}))

    def test_the_raid_goes_to_the_town_of_the_map(self):
        self.lists(self.FAR)
        self.set(hunt_direct=False)
        self.town("71", 20, 20, room=4)
        self.colony(status="ready", level=4, ready_at=NOW)
        raid = self.step()["raid"]
        self.assertEqual((raid["target_city_id"], raid["source_city_id"], raid["points"], raid["reason"]), ("71", "555", 29000, "fortaleza vista no mapa"))
        self.assertTrue(raid["check_mark"])
        self.tell("not_founded", now=timezone.now(), avatar_id="700", target_city_id="71", scope="target", gone=True)
        self.assertIsNone(self.step()["raid"])

    def test_the_raid_on_who_is_not_listed_and_its_rest(self):
        self.lists(self.NEAR)
        self.set(hunt_direct=False)
        self.town("71", 20, 20, room=4)
        self.colony(status="ready", level=4, ready_at=NOW)
        self.assertEqual((self.step()["raid"]["player_name"], self.step()["raid"]["points"]), ("Tebas", 0))
        for hours in (60, 50, 40, 30):
            PiracyRaid.objects.create(game_account=self.ga, avatar_id="700", player_name="Tebas", status="lost", sent_at=NOW - timedelta(hours=hours),
                                      back_at=NOW - timedelta(hours=hours - 1), beaten=False, crew=2000)
        self.assertIsNone(self.step()["raid"])


for name in [n for n in dir(Base) if n.startswith("test_") and n not in ClimbTests.__dict__]:
    setattr(ClimbTests, name, None)                              # those of the base run in their own file


class ClimbLogTests(SimpleTestCase):
    def test_what_the_log_says(self):
        for message, text, note in (
                ("Recursos para a colônia perto de Keow: 4.600 de madeira e 2.600 de mármore, de Addio; chegam em 1.145 min", "para a colônia", "chegam em 19h"),
                ("Colônia: armazém nível 1 em obra, pronto em 1 min", "Armazém da colônia", "para caber"),
                ("Recursos de Addio para a colônia não saíram: o jogo recusou", "Addio", "recusou"),
                ("Reservas de construção não lidas, nada sai agora: fora", "esperam", "reservas"),
                ("Colônia perto de Keow: o jogo não aceitou o nome 'Avisei'", "não aceitou", "Keow"),
                ("12 mercantes livres: os recursos da colônia saem agora.", "12 barcos", "os recursos"),
                ("Colônia a caminho de [68:74], perto de Undercover (fora da lista); chega em 120 min, saindo de Addio", "[68:74]", "fora da lista"),
                ("Assalto em Undercover (fora da lista, fortaleza vista no mapa) da colônia; chega em 10 min, volta em 20 min", "fora da lista", "mapa")):
            with self.subTest(message):
                told = tell(message, LogContext({}), ("piracy",))
                self.assertIn(text, strip_tags(told["text"]))
                self.assertIn(note, strip_tags(told["note"]))
