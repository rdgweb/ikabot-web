"""N-420: a target keeps its place on the page when its reading runs out, and can be found by the city's name."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.espionage.models import SpyReport
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.worldintel.models import PlayerMark, WorldDump, WorldDumpCity, WorldDumpIsland

from .services.targets import raid_targets


class TabTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.node = Node.objects.create(name="Agente", transport="https")
        self.account = Account.objects.create(node=self.node, label="A", email="a@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, name="Ícaro", server_id="s78-br",
                                             server_number=78, server_language="br")
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, cities=[{"id": 55, "x": 49, "y": 50, "name": "Perto"}])
        self.dump = WorldDump.objects.create(account=self.account, game_account=self.ga, captured_at=self.now)
        self.island = WorldDumpIsland.objects.create(dump=self.dump, island_id="32", x=50, y=50)
        self.city("1", "Aberta", 48)
        self.city("2", "Vilhena Up", -2)
        self.city("3", "Cujubim", -30)
        self.city("4", "Antiga", -24 * 8)
        self.city("5", "Sem Nada", 48, wood=900)
        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="pw"))

    def city(self, cid, name, hours, wood=500_000):
        WorldDumpCity.objects.create(dump=self.dump, island=self.island, game_city_id=cid, owner_name="Dono " + cid, type="city", ally_tag="ABC")
        SpyReport.objects.create(game_account=self.ga, report_id=cid, target_city_id=cid, target_city_name=name, target_owner="Dono " + cid,
                                 target_owner_id="4" + cid, target_x=50, target_y=50, mission_id=5, result_status="sucesso",
                                 data_json={"wood": wood}, expires_at=self.now + timedelta(hours=hours))

    def raid(self, city, *queue):
        return Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1008, status="scheduled",
                                  inputs_json=json.dumps({"target_city_id": city, "raid_position": 1,
                                                          "raid_queue": [{"city": c, "name": c, "origin": "Perto", "total": 1} for c in queue]}))

    def page(self, target="tg-list", **params):
        return self.client.get(reverse("worldintel:targets"), {"view": "raid", "min": "100000", **params}, HTTP_HX_TARGET=target)

    def shown(self, **params):
        page = self.page(**params)
        return [t["name"] for t in page.context["targets"]], {t["key"]: t["count"] for t in page.context["tabs"]}

    def test_a_reading_that_ran_out_goes_to_its_own_tab(self):
        self.assertEqual(self.shown(), (["Aberta"], {"open": 1, "raiding": 0, "vacation": 0, "expired": 3, "ignored": 0}))
        names, _ = self.shown(tab="expired")
        self.assertEqual(sorted(names), ["Antiga", "Cujubim", "Vilhena Up"])       # N-421: the one of 8 days ago too
        page = self.page(tab="expired")
        self.assertContains(page, "Espionar de novo", count=3)
        self.assertContains(page, "input_target_city_id=2")
        self.assertContains(page, 'class="tg-sel"', count=3)
        self.assertContains(page, "tg-individual", count=3)
        self.assertContains(page, "data-tg-select-all")
        self.assertContains(page, "pode ter mudado")

    def test_what_is_raided_or_queued_never_leaves_the_page(self):
        self.raid("3", "4", "5")                                                     # expired, long expired, nothing left
        names, count = self.shown(tab="raiding", tmax="1", undefended="1", hide_raided="1", min="1000000")
        self.assertEqual((sorted(names), count["raiding"]), (["Antiga", "Cujubim", "Sem Nada"], 3))
        page = self.page(tab="raiding")
        self.assertContains(page, "Saqueando")
        self.assertContains(page, "Na fila · 2º")
        self.assertContains(page, "Ícaro")
        self.assertNotContains(page, "Espionar de novo")
        self.assertEqual(self.shown()[1], {"open": 1, "raiding": 3, "vacation": 0, "expired": 1, "ignored": 0})

    def test_only_the_page_takes_the_expired_ones(self):
        self.raid("3")
        plain = raid_targets(self.account.organization, "s78-br", min_total=100_000)["targets"]
        self.assertEqual([t["name"] for t in plain], ["Aberta"])

    def test_ignored_ones_keep_their_tab_and_the_old_address(self):
        PlayerMark.objects.create(organization=self.account.organization, server_id="s78-br", kind=PlayerMark.KIND_IGNORE_CITY,
                                  owner_id="1", owner_name="1")
        for params in ({"tab": "ignored"}, {"ignored": "1"}):
            self.assertEqual(self.shown(**params)[0], ["Aberta"])
        self.assertEqual(self.shown(tab="qualquer")[0], [])

    def test_the_search_finds_the_city_in_any_tab(self):
        self.raid("3")
        found = self.page("tgWhoList", q="vilh")
        self.assertContains(found, 'data-who="city:2"')
        self.assertContains(found, 'data-tab="expired"')
        self.assertContains(self.page("tgWhoList", q="cujub"), "em saque")
        self.assertContains(self.page("tgWhoList", q="50:50"), "data-who=\"city:", count=4)          # the poor one is under the minimum
        self.assertContains(self.page("tgWhoList", q="zzz"), "Nenhum alvo encontrado")
        self.assertEqual(self.shown(tab="expired", who="city:2")[0], ["Vilhena Up"])
        full = self.page("", who="city:2")
        self.assertContains(full, 'name="who" value="city:2"')
        self.assertContains(full, "Vilhena Up")
        self.assertContains(full, 'data-tg-tab="expired"', count=2)                 # the empty tab points to where it is

    def test_the_link_opens_the_spy_form(self):
        form = self.client.get(reverse("jobs:job-form"), {"action": "15", "ga": str(self.ga.pk), "input_target_city_id": "2",
                                                         "input_island_id": "32"}, HTTP_HX_REQUEST="true")
        self.assertEqual(form.status_code, 200)

    def test_the_queue_says_whose_the_city_is_and_where(self):
        self.raid("2", "1", "99")
        now, first, unread = self.page().context["raid_queues"][0]["rows"]
        self.assertEqual((now["name"], now["owner"], now["coords"]), ("Vilhena Up", "Dono 2", "50:50"))
        self.assertEqual((first["owner"], first["coords"]), ("Dono 1", "50:50"))
        self.assertEqual((unread["owner"], unread["coords"]), ("", ""))
        self.assertContains(self.page(), "Dono 1 [50:50] · sai de Perto")
