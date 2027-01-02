"""N-469: which accounts go for a marked player, and what its card says."""
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account
from apps.diplomacy.tests_n412 import friend
from apps.orgs.models import Organization
from apps.piracy import hunt
from apps.piracy.marked import cards
from apps.piracy.models import PiracyColony, PiracyRaid
from apps.piracy.ranking import board
from apps.piracy.tests_n441_hunt import NOW, HuntBase
from apps.worldintel.models import PlayerMark, WorldDumpCity, WorldDumpIsland


class MarkedTests(HuntBase):
    def setUp(self):
        super().setUp()
        self.set(last_complete_crew_points=2500, last_fortress_level=3)
        self.towns(self.other, palace=2)
        self.rival = self.new_job(self.other, last_complete_crew_points=2500, last_fortress_level=3)
        self.mark = self.marks("Vizinho", "600")

    def marks(self, name, owner_id):
        return PlayerMark.objects.create(organization=self.org, server_id="s78-br", kind="pirate_target", owner_id=owner_id, owner_name=name)

    def lists(self, *players):
        players = players or (self.NEAR,)
        self.list(19, *((place, score - 1000, *rest) for place, score, *rest in players))      # gathering since the day before
        self.list(20, *players)

    def card(self, now=NOW, name="Vizinho"):
        return next(c for c in cards(self.org, "s78-br", now) if c["name"] == name)

    def save(self, *accounts, mark=None):
        return self.client.post(reverse("worldintel:pirate-accounts", args=[(mark or self.mark).pk]), {"account": [str(a) for a in accounts], "dump": str(self.dump.pk)})

    def test_only_the_chosen_account_raids_the_marked_player(self):
        self.lists()
        self.mark.accounts.set([self.other])
        self.assertIsNone(self.step()["raid"])                                          # it could, but is not the one
        self.assertEqual(self.step(ga=self.other, job=self.rival)["raid"]["player_name"], "Vizinho")

    def test_nobody_goes_in_the_place_of_the_chosen_one(self):
        self.lists()
        self.mark.accounts.set([self.other])
        self.assertIsNone(self.step(ga=self.other, job=self.rival, crew=100)["raid"])
        self.assertIsNone(self.step()["raid"])

    def test_without_a_choice_any_account_goes_and_the_others_are_not_touched(self):
        self.lists(self.NEAR, self.FAR)
        self.assertEqual(self.step()["raid"]["player_name"], "Vizinho")
        PiracyRaid._base_manager.all().delete()
        self.mark.owner_name, self.mark.owner_id = "Tebas", "700"                        # somebody else is the marked one
        self.mark.save()
        self.mark.accounts.set([self.other])
        self.assertEqual(self.step()["raid"]["player_name"], "Vizinho")

    def test_the_colony_is_founded_only_by_the_chosen_one(self):
        self.lists(self.FAR)
        mark = self.marks("Tebas", "700")
        mark.accounts.set([self.other])
        self.assertEqual([o for o in self.step()["orders"] if o["do"] == "found"], [])
        self.assertEqual([o["player_name"] for o in self.step(ga=self.other, job=self.rival)["orders"] if o["do"] == "found"], ["Tebas"])

    def test_the_ranking_shows_only_who_may_go(self):
        self.lists()
        def reach():
            return [f["account"] for line in board(self.org, "s78-br", self.dump)["lines"] if line.get("name") == "Vizinho" for f in line["reach"]]
        self.assertEqual(sorted(reach()), ["Aquiles", "Navegante"])
        self.mark.accounts.set([self.other])
        self.assertEqual(reach(), ["Navegante"])

    def test_the_card_says_why_the_player_was_not_raided(self):
        self.assertEqual(self.card()["why"], "Esperando a primeira lista da rodada")
        self.list(19, self.NEAR)
        self.list(20, self.FAR)
        self.assertEqual((self.card()["why"], self.card()["score"], self.card()["listed"]), ("Fora de vista desde 19/12", 30000, False))
        self.marks("Ninguém", "999")
        self.assertEqual(self.card(name="Ninguém")["why"], "Ainda não apareceu no ranking desta rodada")
        self.list(20, self.FAR, (30, 9000, *self.NEAR[2:]))
        self.assertEqual(self.card()["why"], "Caiu de 30.000 para 9.000: converteu ou foi roubado")

    def test_the_card_agrees_with_the_decision_of_the_job(self):
        self.lists()
        for crew, points, goes in ((2500, 30000, True), (100, 0, False)):
            with self.subTest(crew=crew):
                self.set(last_complete_crew_points=crew, last_capture_points=points)
                self.mark.accounts.set([self.ga])
                card = self.card()
                self.assertEqual((card["tone"] == "ok", bool(self.step(crew=crew, points=points)["raid"])), (goes, goes))
                PiracyRaid._base_manager.all().delete()
        self.assertEqual(card["why"], "Aquiles: faltam 1.700 de tripulação")

    def test_what_is_going_on_comes_first(self):
        self.lists()
        PiracyColony.objects.create(game_account=self.ga, status="sailing", avatar_id="600", player_name="Vizinho", x=2, y=1, level=1,
                                    arrives_at=NOW + timedelta(hours=2))
        self.assertTrue(self.card()["why"].startswith("Colônia de Aquiles a caminho, chega "))
        PiracyRaid.objects.create(game_account=self.other, avatar_id="600", player_name="Vizinho", status="sent", sent_at=NOW, points=1,
                                  lands_at=NOW + timedelta(minutes=10))
        self.assertTrue(self.card()["why"].startswith("Navegante saiu para roubar, chega "))

    def test_a_chosen_account_without_the_cycle_is_told(self):
        self.lists()
        self.rival.delete()
        self.mark.accounts.set([self.other])
        self.assertEqual(self.card()["why"], "Navegante: sem job de pirataria")

    def test_saving_the_choice(self):
        self.lists()
        answer = self.save(self.other.pk)
        self.assertContains(answer, "Navegante")
        self.assertEqual(list(self.mark.accounts.all()), [self.other])
        self.assertContains(self.save(), "Qualquer conta")
        self.assertEqual(self.mark.accounts.count(), 0)

    def test_an_account_that_does_not_fit_is_refused_and_changes_nothing(self):
        elsewhere = Organization.objects.create(name="Outra", slug="outra")
        stranger = self.character("Estranho", 9, account=Account.objects.create(node=self.node, label="X", email="x@example.com", organization=elsewhere))
        world = self.character("Outro mundo", 8, server="s79-br")
        self.mark.accounts.set([self.ga])
        for account in (stranger.pk, world.pk, "lixo"):
            self.assertEqual(self.save(account).status_code, 404)
        theirs = PlayerMark._base_manager.create(organization=elsewhere, server_id="s78-br", kind="pirate_target", owner_name="Vizinho")
        friend_mark = PlayerMark.objects.create(organization=self.org, server_id="s78-br", kind="multi", owner_name="Rival")
        self.assertEqual([self.save(self.ga.pk, mark=m).status_code for m in (theirs, friend_mark)], [404, 404])
        self.assertEqual(list(self.mark.accounts.all()), [self.ga])

    def rule(self, **rules):
        self.mark.rules = rules
        self.mark.save()

    def goes(self, now=NOW, **state):
        raid = self.step(now, **state)["raid"]
        PiracyRaid._base_manager.filter(status="sent").delete()
        return raid and raid["player_name"]

    def test_the_rules_of_its_own_win_over_those_of_the_account(self):
        self.lists()
        for rules, state, name in (({}, {}, "Vizinho"), ({"hunt_min_points": 40000}, {}, None), ({"hunt_crew": 3000}, {}, None),
                                   ({"hunt_crew": 3000}, {"crew": 3000}, "Vizinho"), ({}, {"crew": 1600, "points": 0}, None),
                                   ({"hunt_crew": 1500}, {"crew": 1600, "points": 0}, "Vizinho")):
            with self.subTest(rules=rules, state=state):
                self.rule(**rules)
                self.assertEqual(self.goes(**state), name)
        self.set(hunt_min_points=50000)
        self.assertIsNone(self.goes())
        self.rule(hunt_min_points=20000)
        self.assertEqual(self.goes(), "Vizinho")

    def test_the_others_keep_the_rules_of_the_account(self):
        self.lists(self.NEAR, self.FAR)
        self.mark.owner_name, self.mark.owner_id = "Tebas", "700"
        self.rule(hunt_min_points=90000, hunt_crew=9000)
        self.assertEqual(self.goes(), "Vizinho")

    def found(self, **state):
        return next((o for o in self.step(**state)["orders"] if o["do"] == "found"), None)

    def test_the_trip_of_its_own_also_reaches_the_agent(self):
        self.lists(self.FAR)
        self.mark.owner_name, self.mark.owner_id = "Tebas", "700"
        self.set(hunt_travel_hours=12)
        self.assertEqual(self.found()["travel_hours"], 12)
        self.rule(hunt_travel_hours=2)
        self.assertIsNone(self.found())
        self.set(hunt_travel_hours=2)
        self.rule(hunt_travel_hours=20)
        self.assertEqual(self.found()["travel_hours"], 20)

    def test_no_colony_leaves_for_a_crew_that_would_not_be_made(self):
        """The points become crew up to what the account asks: more than that, asked by the target alone, has to be there."""
        self.lists(self.FAR)
        self.mark.owner_name, self.mark.owner_id = "Tebas", "700"
        self.rule(hunt_crew=4000)
        self.assertIsNone(self.found(points=90000))
        self.assertIsNotNone(self.found(points=90000, crew=4000))

    def test_days_from_one_raid_to_the_next(self):
        self.lists()
        PiracyRaid.objects.create(game_account=self.ga, avatar_id="600", player_name="Vizinho", status="won", sent_at=NOW - timedelta(days=1), gained=9000,
                                  back_at=NOW - timedelta(hours=23), crew=2000, points=29000)
        self.assertEqual(self.goes(), "Vizinho")
        self.rule(every_days=3)
        self.assertIsNone(self.goes())
        self.assertTrue(self.card()["why"].startswith("Descansa até "))

    def test_the_attempts_of_its_own(self):
        self.lists()
        for hours in (40, 30):
            PiracyRaid.objects.create(game_account=self.ga, avatar_id="600", player_name="Vizinho", status="lost", sent_at=NOW - timedelta(hours=hours),
                                      back_at=NOW - timedelta(hours=hours - 1), beaten=False, crew=2000, points=29000)
        self.assertEqual(self.goes(), "Vizinho")
        self.rule(hunt_tries=2)
        self.assertIsNone(self.goes())

    def test_the_rules_saved_are_only_those_filled_in_and_within_the_limits(self):
        url = reverse("worldintel:pirate-accounts", args=[self.mark.pk])
        self.assertEqual(self.client.post(url, {"hunt_min_points": "25.000", "hunt_travel_hours": "900", "hunt_crew": "", "hunt_tries": "x", "every_days": "3"}).status_code, 200)
        self.mark.refresh_from_db()
        self.assertEqual(self.mark.rules, {"hunt_min_points": 25000, "hunt_travel_hours": 48, "every_days": 3})
        self.client.post(url, {})
        self.mark.refresh_from_db()
        self.assertEqual(self.mark.rules, {})

    def far_room(self, x, y=10):
        """Tebas is in [10:10] and the only place left there is now in another island."""
        WorldDumpCity.objects.filter(dump=self.dump, type="empty").delete()
        isle = WorldDumpIsland.objects.create(dump=self.dump, island_id="6000", x=x, y=y, resource_type=1, city_count=0)
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=5, game_city_id="", type="empty")

    def test_whether_a_colony_of_level_two_reaches_the_player(self):
        self.lists(self.FAR)
        mark = self.marks("Tebas", "700")
        mark.accounts.set([self.ga])
        room = self.card(name="Tebas")["room"]
        self.assertEqual((room["ok"], room["level"], room["gap"]), (True, 1, 0))
        for x, level, goes in ((12, 2, True), (14, 4, True), (15, 5, False), (30, None, False)):
            with self.subTest(x=x):
                self.far_room(x)
                card, order = self.card(name="Tebas"), self.found()
                self.assertEqual((card["room"]["ok"], card["room"]["level"], card["tone"] == "ok", bool(order)), (goes, level, goes, goes))
        self.assertEqual(card["why"], "Aquiles: sem vaga ao alcance da colônia nível 4")

    def test_a_town_made_to_raid_is_called_movable(self):
        self.lists(self.FAR)
        self.marks("Tebas", "700")
        for level, mobile in ((40, False), (1, True)):
            WorldDumpCity.objects.filter(dump=self.dump, owner_id="700").update(level=level)
            self.assertEqual(self.card(name="Tebas")["mobile"], mobile)

    def test_who_is_not_in_the_list_shows_the_last_fortress_on_the_map(self):
        self.lists(self.FAR)
        self.marks("Sumido", "999")
        self.assertIsNone(self.card(name="Sumido")["spot"])
        isle = WorldDumpIsland.objects.create(dump=self.dump, island_id="6001", x=40, y=41, resource_type=1, city_count=2)
        for name, actions in (("Outra", []), ("Forte", {"piracy_raid": 6})):
            WorldDumpCity.objects.create(dump=self.dump, island=isle, position=len(name), game_city_id=name, type="city", name=name,
                                         level=40, owner_id="999", owner_name="Sumido", actions_json=actions)
        card = self.card(name="Sumido")
        self.assertEqual((card["spot"], card["town"], card["mobile"], card["tone"]), ((40, 41), "Forte", False, "off"))
        self.assertFalse(card["room"]["ok"])
        self.assertNotEqual((self.found() or {}).get("avatar_id"), "999")

    def test_a_reason_shared_by_all_is_said_once(self):
        self.lists(self.FAR)
        self.marks("Tebas", "700")
        self.far_room(15)
        self.assertEqual(self.card(name="Tebas")["why"], "Sem vaga ao alcance da colônia nível 4")

    def test_a_friend_has_no_card(self):
        self.lists()
        self.befriend(friend(600, "Vizinho"))
        self.assertEqual(cards(self.org, "s78-br", NOW), [])

    def test_the_page(self):
        url = reverse("worldintel:targets") + f"?view=pirate&dump={self.dump.pk}"
        self.lists()
        with patch.object(timezone, "now", return_value=NOW):
            page = self.client.get(url)
        self.assertContains(page, "Alvos marcados")
        self.assertContains(page, "Qualquer conta")
        self.assertNotContains(page, "{#")
        self.mark.delete()
        self.assertNotContains(self.client.get(url), "Alvos marcados")
