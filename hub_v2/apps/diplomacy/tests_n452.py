"""N-452: friends added in the hub, and the alliance that counts for the account that is in it."""
from datetime import timedelta

from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.diplomacy import inbox, interactions
from apps.diplomacy.tests_n412 import Base, friend
from apps.orgs.models import Organization
from apps.piracy import hunt
from apps.piracy.models import PiracyRank
from apps.piracy.ranking import board
from apps.worldintel.models import PlayerMark, WorldDumpCity, WorldDumpIsland, WorldDumpPlayer
from apps.worldintel.services import marks


class AddedFriendTests(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        for pk, name, tag in ((501, "Heitor", "VIP"), (777, "Rival", ""), (778, "Rivalina", ""), (1, "Aquiles", "")):
            WorldDumpPlayer.objects.create(dump=self.dump, owner_id=str(pk), owner_name=name, ally_tag=tag)
        self.url = reverse("diplomacy:friend-add")

    def add(self, *ids):
        return self.client.post(self.url, {"jogador": [str(i) for i in ids]})

    def test_the_search_finds_people_and_leaves_the_own_accounts_out(self):
        names = lambda text: [p["name"] for p in inbox.search_people(self.org, "s78-br", text)["people"]]
        self.assertEqual((names("rival"), names("Aquiles"), names("r")), (["Rival", "Rivalina"], [], []))
        many = inbox.search_people(self.org, "s78-br", "Heitor, rival\nNinguém")
        self.assertEqual(([p["name"] for p in many["people"]], many["missing"]), (["Heitor", "Rival"], ["Ninguém"]))
        self.assertContains(self.client.get(self.url, {"nome": "Heitor, Rival"}), "Adicionar os 2")
        self.assertContains(self.client.get(self.url, {"nome": "aquiles"}), "Conta sua: Aquiles")

    def test_an_added_friend_is_never_a_target(self):
        self.assertEqual(marks.friend_target(self.ga, city_id="9002"), "")
        page = self.client.post(self.url, {"jogador": ["777"]}, HTTP_HX_REQUEST="true")
        self.assertContains(page, "Rival")
        self.assertContains(page, "1 amigo ·")                                       # the total on top comes along
        self.add(777)                                                                # twice is once
        self.assertEqual(PlayerMark.objects.filter(kind="friend").count(), 1)
        self.assertEqual(marks.friend_target(self.ga, city_id="9002"), "Rival")
        self.assertEqual(marks.friend_target(self.ga, owner_name="RIVAL"), "RIVAL")
        self.assertIn("777", marks.off_limits(self.org, "s78-br")[0])
        self.assertEqual(interactions.check_many(self.ga, cities=["9002"], attack=True)["9002"].code, "friend")

    def test_the_card_shows_who_was_added_and_removes_it(self):
        self.befriend(friend(501, "Heitor"))
        self.add(501, 777)
        people = {p["name"]: p for p in inbox.friends(self.org)["friends"]}
        self.assertEqual((people["Heitor"]["state"], people["Rival"]["state"]), ("online", "added"))
        self.assertEqual({p["name"] for p in inbox.friends(self.org, state="added")["friends"]}, {"Heitor", "Rival"})
        self.assertEqual({p["name"] for p in inbox.friends(self.org, account=str(self.other.pk))["friends"]}, {"Rival"})
        self.assertEqual(self.client.get(reverse("diplomacy:friends")).status_code, 200)
        self.client.post(self.url, {"remover": str(people["Rival"]["added"])})
        self.assertEqual([p["name"] for p in inbox.friends(self.org)["friends"] if p.get("added")], ["Heitor"])

    def test_another_organization_neither_sees_nor_removes_it(self):
        other = Organization.objects.create(name="Outra", slug="outra")
        mark = PlayerMark._base_manager.create(organization=other, server_id="s78-br", kind="friend", owner_id="777", owner_name="Rival")
        self.assertEqual((marks.friends(self.org, "s78-br"), inbox.friends(self.org)["friends"]), ((set(), set()), []))
        self.assertEqual(self.client.post(self.url, {"remover": str(mark.pk)}).status_code, 404)
        self.assertEqual(self.add(999).status_code, 400)

    def test_the_player_page_adds_and_removes(self):
        page = reverse("worldintel:player-detail") + f"?owner_id=777&owner_name=Rival&dump={self.dump.pk}"
        self.assertContains(self.client.get(page), 'value="friend"')
        data = {"dump": str(self.dump.pk), "kind": "friend", "owner_id": "777", "owner_name": "Rival"}
        self.client.post(reverse("worldintel:player-mark"), data)
        self.assertContains(self.client.get(page), "Nunca é alvo")
        self.client.post(reverse("worldintel:player-mark"), data)
        self.assertFalse(PlayerMark.objects.filter(kind="friend").exists())


class FriendAllianceTests(Base):
    """N-453: a whole alliance added by hand."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.url, isle = reverse("diplomacy:friend-add"), WorldDumpIsland.objects.get(dump=self.dump)
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=7, type="city", owner_id="1", owner_name="Aquiles", ally_tag="-ĐŤ-")
        WorldDumpCity.objects.filter(owner_name__in=("Rival", "Heitor")).update(ally_tag="-ĐŤ-")

    def test_the_tag_is_found_as_a_person_types_it(self):
        found = lambda text: [(t["tag"], t["n"], t["friend"]) for t in inbox.search_people(self.org, "s78-br", text)["tags"]]
        self.assertEqual((found("dt"), found("xy"), found("d")), ([("-ĐŤ-", 3, False)], [], []))
        self.assertContains(self.client.get(self.url, {"nome": "DT"}), "aliança · 3 jogadores")

    def test_its_members_are_never_targets_and_the_own_account_is_not_one_of_them(self):
        self.assertContains(self.client.post(self.url, {"alianca": "-ĐŤ-"}), "-ĐŤ-")
        self.client.post(self.url, {"alianca": "-ĐŤ-"})
        mark = PlayerMark.objects.get(kind="friend_tag")
        self.assertEqual(marks.friends(self.org, "s78-br"), ({"501", "777"}, {"heitor", "rival"}))
        self.assertEqual(marks.friend_target(self.ga, city_id="9002"), "Rival")
        self.assertEqual(interactions.check_many(self.ga, cities=["9002"], attack=True)["9002"].code, "friend")
        WorldDumpCity.objects.filter(owner_name="Rival").update(ally_tag="")          # left the alliance
        self.assertEqual(marks.friend_target(self.ga, city_id="9002"), "")
        self.assertEqual([(a["tag"], a["server"]) for a in inbox.friends(self.org)["alliances"]], [("-ĐŤ-", "s78-br")])
        self.client.post(self.url, {"remover": str(mark.pk)})
        self.assertEqual(marks.friends(self.org, "s78-br"), (set(), set()))

    def test_a_map_still_being_read_does_not_leave_them_unprotected(self):
        from datetime import timedelta

        from apps.worldintel.models import WorldDump

        self.client.post(self.url, {"alianca": "-ĐŤ-"})
        half = WorldDump.objects.create(account=self.dump.account, game_account=self.dump.game_account, status="in_progress",
                                        captured_at=self.dump.captured_at + timedelta(days=1))
        self.assertEqual(marks.friends(self.org, "s78-br")[1], {"heitor", "rival"})
        WorldDump.objects.filter(pk=half.pk).update(status="complete")
        self.assertEqual(marks.friends(self.org, "s78-br")[1], set())                # finished: now it is the map

    def test_an_unknown_tag_is_refused_and_another_organization_is_not_touched(self):
        self.assertEqual(self.client.post(self.url, {"alianca": "NADA"}).status_code, 400)
        PlayerMark._base_manager.create(organization=Organization.objects.create(name="Outra", slug="outra"), server_id="s78-br",
                                        kind="friend_tag", owner_name="-ĐŤ-")
        self.assertEqual(marks.friends(self.org, "s78-br"), (set(), set()))


class AllianceByAccountTests(Base):
    """Aquiles is in VIP, Navegante in none, Teseu is not on the map; Rival is in VIP."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.lost = self.character("Teseu", 3)
        isle = WorldDumpIsland.objects.get(dump=self.dump)
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=7, type="city", owner_name="Aquiles", ally_tag="VIP")
        WorldDumpCity.objects.create(dump=self.dump, island=isle, position=8, type="city", owner_name="Navegante", ally_tag="")
        WorldDumpCity.objects.filter(owner_name="Rival").update(ally_tag="VIP")
        now = timezone.now()
        PiracyRank._base_manager.create(organization=self.org, server_id="s78-br", list_at=now - timedelta(hours=1), read_at=now,
                                        round_ends=now + timedelta(days=5), avatar_id="777", player_name="Rival", city_id="9002",
                                        island_id="4494", place=5, score=30000)

    def able(self):
        field = hunt.Field(self.org, "s78-br", looking=True)
        return [ga.name for ga in (self.ga, self.other, self.lost) if field.allowed(field.listed[0], ga.pk, 1000)]

    def test_only_the_account_of_the_alliance_spares_it(self):
        self.assertEqual(self.able(), ["Navegante"])                                 # not on the map: not known, so it stays out
        line = next(i for i in board(self.org, "s78-br", self.dump)["lines"] if i.get("name") == "Rival")
        self.assertEqual((line["who"], line["allied"]), ("", True))

    def test_the_reach_names_only_who_may_go(self):
        from apps.game.models import AccountSnapshot
        AccountSnapshot.objects.update(cities=[{"id": 1, "name": "Porto", "x": 86, "y": 88, "buildings": [{"building": "pirateFortress", "level": 5}]}])
        line = next(i for i in board(self.org, "s78-br", self.dump)["lines"] if i.get("name") == "Rival")
        self.assertEqual([f["account"] for f in line["reach"]], ["Navegante"])

    def test_a_friend_is_spared_by_all(self):
        marks.add_friends(self.org, "s78-br", [("777", "Rival")])
        self.assertEqual(self.able(), [])

    def test_at_the_time_of_the_attack_the_island_just_read_decides(self):
        """N-455: the agent sends the island and asks: who joined or left an alliance since the map is told apart."""
        def ask(ga, **more):
            answer = self.api("/api/agent/interactions/check/", {"game_account_id": str(ga.pk), "city_ids": ["9002"], "purpose": "attack", **more})
            return answer.json()["verdicts"]["9002"]["code"]

        def read(tag):
            cities = [{"id": "9002", "position": 2, "type": "city", "name": "C", "owner_id": "777", "owner_name": "Rival", "ally_id": "5", "ally_tag": tag, "level": 9}]
            self.assertEqual(self.api("/api/agent/worldintel/islands/refresh/", {"game_account_id": str(self.ga.pk), "island": {
                "island_id": "4494", "x": 86, "y": 88, "resource_type": 1, "cities": cities}}).status_code, 200)

        WorldDumpCity.objects.filter(owner_name="Rival").update(ally_tag="")                # the old map: in no alliance
        self.assertEqual((ask(self.ga, allies=True), ask(self.ga)), ("ok", "ok"))
        WorldDumpCity.objects.create(dump=self.dump, island=WorldDumpIsland.objects.create(dump=self.dump, island_id="5000", x=1, y=1), position=1,
                                     type="city", owner_name="Aquiles", ally_tag="VIP")
        read("VIP")
        self.assertEqual((ask(self.ga, allies=True), ask(self.other, allies=True), ask(self.ga)), ("friend", "ok", "ok"))
        PlayerMark._base_manager.create(organization=self.org, server_id="s78-br", kind="friend_tag", owner_name="NOVA")
        read("NOVA")
        self.assertEqual((ask(self.ga), ask(self.other)), ("friend", "friend"))
        read("OUTRA")
        self.assertEqual(ask(self.ga, allies=True), "ok")

    def test_what_the_account_read_of_itself_after_the_map_comes_first(self):
        from apps.game.models import AccountSnapshot
        shot = AccountSnapshot.objects.filter(game_account=self.other)
        for hours, able in ((-5, ["Navegante"]), (5, [])):                          # before the map, after it
            shot.update(base_snapshot={"alliance": {"tag": "VIP", "id": "5", "updated_at": (self.dump.captured_at + timedelta(hours=hours)).isoformat()}})
            self.assertEqual(self.able(), able)
