"""N-423: readings and the world map shared among who takes part — and nothing of who spied."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.combat.models import CombatReport
from apps.espionage.models import SpyReport
from apps.espionage.services import sharing
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs.models import Membership, Organization
from apps.orgs.services import preferences_of
from apps.worldintel.models import WorldDump, WorldDumpCity, WorldDumpIsland, WorldDumpPlayer
from apps.worldintel.services import shared_map
from apps.worldintel.services.targets import raid_targets
from core.auth.tokens import hash_agent_token

WORLD = "s78-br"
SECRETS = ("EspiaoSecreto", "ContaSecreta", "CidadeSecreta", "Norte Secreto", "MapaSecreto", "relatorio-secreto")


class Customer:
    def __init__(self, name, character, city, share):
        self.org = Organization.objects.create(name=name, slug=character.lower())
        self.user = get_user_model()(username=character.lower())
        self.user._own_organization = True
        self.user.set_password("x")
        self.user.save()
        Membership.objects.create(organization=self.org, user=self.user, role="owner")
        self.token = f"token-{character}"
        self.node = Node.objects.create(name=f"no-{character}", organization=self.org, transport="https",
                                        agent_token_hash=hash_agent_token(self.token))
        self.account = Account._base_manager.create(node=self.node, label=f"Conta{character[-7:]}", email=f"{character}@example.com",
                                                    password_enc="x", organization=self.org)
        self.ga = GameAccount._base_manager.create(account=self.account, lobby_account_id=self.org.pk.int % 10**8, name=character,
                                                   server_id=WORLD, server_number=78, server_language="br")
        AccountSnapshot._base_manager.create(account=self.account, game_account=self.ga, cities=[{"id": city, "x": 50, "y": 50, "name": f"Cidade de {character}"}])
        self.share(share)

    def share(self, on):
        prefs = preferences_of(self.org)
        prefs.share_readings = on
        prefs.save()
        cache.clear()


class SharingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Customer("Norte Secreto", "EspiaoSecreto", 900, True)
        self.b = Customer("Sul", "Leitor", 901, True)
        self.c = Customer("Leste", "Fora", 902, False)
        self.dump = self.map_of(self.a)
        self.read("1", 5, {"wood": 500_000})
        self.read("1", 6, {"troops_data": [{"category": "Tropas", "units": [{"name": "Hoplita", "count": 7}]}]})

    def map_of(self, who, cities=("1", "2", "900"), age=0):
        dump = WorldDump._base_manager.create(account=who.account, game_account=who.ga, scope_mode="region", status="complete",
                                              title="MapaSecreto", captured_at=timezone.now() - timedelta(days=age))
        island = WorldDumpIsland._base_manager.create(dump=dump, island_id="32", x=51, y=50, name="Ilha")
        for cid in cities:
            WorldDumpCity._base_manager.create(dump=dump, island=island, game_city_id=cid, name=f"Alvo {cid}", owner_id=f"p{cid}",
                                               owner_name=f"Dono {cid}", type="city", state="inactive", level=10)
            WorldDumpPlayer._base_manager.create(dump=dump, owner_id=f"p{cid}", owner_name=f"Dono {cid}")
        return dump

    def read(self, city, mission, data, who=None, hours=48, ok=True, **extra):
        who = who or self.a
        return SpyReport._base_manager.create(
            game_account=who.ga, report_id=f"relatorio-secreto-{SpyReport._base_manager.count()}", source_city_id="900", target_city_id=city,
            target_city_name=f"Alvo {city}", target_owner=f"Dono {city}", target_owner_id=f"p{city}", target_x=51, target_y=50,
            mission_id=mission, result_status="sucesso" if ok else "falhou", data_json=data, agents_sent=9,
            report_html="<p>ContaSecreta CidadeSecreta</p>", report_text="CidadeSecreta", expires_at=timezone.now() + timedelta(hours=hours), **extra)

    def agent(self, who, path, method="get", **data):
        headers = {"HTTP_X_AGENT_TOKEN": who.token, "HTTP_X_AGENT_NODE_ID": str(who.node.pk)}
        call = self.client.get(path, data, **headers) if method == "get" else self.client.post(path, data, content_type="application/json", **headers)
        return call

    def targets_of(self, who):
        answer = self.agent(who, "/api/agent/worldintel/spy-targets/", skip_if_valid="1", missions="5,6", game_account_id=str(who.ga.pk),
                            prioritize="1")
        self.assertEqual(answer.status_code, 200, answer.content[:300])
        return {t["game_city_id"]: t["missing_missions"] for t in answer.json()["targets"]}

    def known(self, who):
        return sorted(sharing.readings(who.org, WORLD).values_list("target_city_id", "mission_id"))

    def test_only_who_takes_part_receives_and_leaving_ends_it_at_once(self):
        self.assertEqual(self.known(self.b), [("1", 5), ("1", 6)])
        self.assertEqual(self.known(self.c), [])
        self.a.share(False)
        self.assertEqual(self.known(self.b), [])                                    # nobody offers without choosing to
        self.a.share(True)
        self.b.share(False)
        self.assertEqual(self.known(self.b), [])                                    # nor receives

    def test_what_never_crosses(self):
        for city, extra in (("901", {}), ("900", {}), ("5", {"hours": -1}), ("6", {"ok": False})):
            self.read(city, 5, {"wood": 1}, **extra)                                # members' cities, expired, failed
        self.read("7", 1, {})                                                       # the spies' trip is not a reading
        self.assertEqual(self.known(self.b), [("1", 5), ("1", 6)])
        CombatReport._base_manager.create(game_account=self.a.ga, target_city_id="1", total_loot=1000, finished=True, combat_id=1,
                                          combat_date=timezone.now() + timedelta(minutes=1), combat_type="land")
        self.assertEqual(self.known(self.b), [("1", 6)])                            # raided after it was read: spy again

    def test_nobody_spies_twice_and_who_is_late_waits(self):
        self.assertEqual(self.targets_of(self.b), {"2": [5, 6], "900": [5, 6]})     # the map too came from the other
        Job._base_manager.create(account=self.a.account, game_account=self.a.ga, node=self.a.node, action_code=15, status="running",
                                 inputs_json=json.dumps({"target_city_id": "2"}))
        self.assertNotIn("2", self.targets_of(self.b))
        self.map_of(self.c)
        self.assertEqual(set(self.targets_of(self.c)), {"1", "2", "900"})           # who is out: as always
        covered = self.agent(self.b, "/api/agent/espionage/missions-covered/", target_city_id="1", game_account_id=str(self.b.ga.pk)).json()
        self.assertEqual(covered["covered"], [5, 6])
        intel = self.agent(self.b, "/api/agent/espionage/intel/", target_city_id="1", game_account_id=str(self.b.ga.pk)).json()
        self.assertEqual(intel["resources"]["wood"], 500_000)

    def test_the_pages_never_tell_who_spied_or_whose_map_it_is(self):
        self.client.force_login(self.b.user)
        pages = {name: self.client.get(reverse(f"worldintel:{name}"), params, **extra) for name, params, extra in (
            ("targets", {"view": "raid", "min": "1000"}, {"HTTP_HX_TARGET": "tg-list"}), ("dumps", {}, {}), ("players", {}, {}), ("map", {}, {}),
            ("city-detail", {"city_id": "1"}, {}), ("player-detail", {"owner_name": "Dono 1"}, {}))}
        pages["espionage"] = self.client.get(reverse("espionage:list"))
        pages["card"] = self.client.get(reverse("espionage:sharing"))
        for name, page in pages.items():
            self.assertEqual(page.status_code, 200, name)
            for secret in SECRETS:
                self.assertNotContains(page, secret, msg_prefix=name)
        self.assertContains(pages["targets"], "Compartilhado")
        self.assertContains(pages["targets"], "Hoplita")
        self.assertContains(pages["dumps"], "Mapa compartilhado")
        self.assertNotContains(pages["dumps"], "Excluir dump")
        self.assertContains(pages["city-detail"], "500")
        self.assertContains(pages["card"], "<b>2</b> recebidas")

    def test_the_data_of_the_map_tells_nothing_either(self):
        self.client.force_login(self.b.user)
        for name, params in (("atlas", {}), ("atlas", {"ids": "32"}), ("map-data", {}), ("map-island", {"island": "32"}), ("islands", {})):
            answer = self.client.get(reverse(f"worldintel:{name}"), params)
            self.assertEqual(answer.status_code, 200, name)
            for secret in SECRETS:
                self.assertNotIn(secret, answer.content.decode(), name)

    def test_the_kept_summary_of_a_map_is_each_organizations_own(self):
        from apps.worldintel.services.world_map import map_summary

        mine, theirs = map_summary(shared_map.newest(self.a.org, WORLD)), map_summary(shared_map.newest(self.b.org, WORLD))
        self.assertEqual(mine, theirs)
        self.read("2", 5, {"wood": 7}, who=self.b, hours=48)
        self.b.share(False)                                                         # clears what was kept
        read = map_summary(self.dump)                                               # A no longer receives what B read
        self.b.share(True)
        self.assertNotEqual(map_summary(self.dump), read)
        self.b.share(False)
        self.client.force_login(self.b.user)
        self.assertEqual(self.client.get(reverse("worldintel:map-data")).json(), {"islands": []})     # the map is gone with it

    def test_a_shared_map_cannot_be_deleted_and_stays_the_owners(self):
        self.client.force_login(self.b.user)
        self.assertEqual(self.client.post(reverse("worldintel:dump-delete", args=[self.dump.pk])).status_code, 404)
        self.dump.refresh_from_db()
        self.assertEqual((self.dump.account, self.dump.title), (self.a.account, "MapaSecreto"))

    def test_the_newest_map_is_used_and_another_is_not_made(self):
        self.assertEqual(shared_map.newest(self.b.org, WORLD).pk, self.dump.pk)
        self.assertIn("já está em Inteligência", shared_map.why_not_another(self.b.org, WORLD))
        self.assertEqual(shared_map.why_not_another(self.a.org, WORLD), "")         # its owner may read it again
        self.assertEqual(shared_map.why_not_another(self.c.org, WORLD), "")
        WorldDump._base_manager.filter(pk=self.dump.pk).update(captured_at=timezone.now() - timedelta(days=31))
        self.assertEqual(shared_map.why_not_another(self.b.org, WORLD), "")
        mine = self.map_of(self.b)
        self.assertEqual((shared_map.newest(self.b.org, WORLD).pk, shared_map.newest(self.a.org, WORLD).pk), (mine.pk, mine.pk))

    def test_the_form_refuses_a_second_map_of_the_world(self):
        form = {"ga": str(self.b.ga.pk), "game_account": str(self.b.ga.pk), "action": "602", "action_code": "602", "dump_mode": "region",
                "input_dump_mode": "region", "region_x_min": 1, "region_y_min": 1, "region_x_max": 99, "region_y_max": 99}
        for who, refused in ((self.b, True), (self.a, False)):
            self.client.force_login(who.user)
            page = self.client.post(reverse("jobs:job-submit"), {**form, "ga": str(who.ga.pk), "game_account": str(who.ga.pk)})
            self.assertEqual("já está em Inteligência" in page.content.decode(), refused)
            self.assertEqual(Job._base_manager.filter(action_code=602, game_account=who.ga).exists(), not refused)

    def test_the_administrator_takes_one_out(self):
        admin = get_user_model().objects.create_superuser("chefe", "chefe@example.com", "x")
        page = reverse("system-organization", args=[self.a.org.pk])
        self.assertEqual(len(sharing.received(self.b.org, WORLD)), 2)
        self.client.force_login(self.b.user)
        self.assertEqual(self.client.post(page, {"action": "sharing_off"}).status_code, 404)
        self.client.force_login(admin)
        self.assertContains(self.client.get(page), "participa")
        self.client.post(page, {"action": "sharing_off"})
        self.assertContains(self.client.get(page), "bloqueada")
        self.assertEqual(sharing.received(self.b.org, WORLD), [])
        self.assertEqual(shared_map.shared_maps(self.b.org, WORLD), [])
        self.client.force_login(self.a.user)                      # its owner cannot switch it back
        self.assertContains(self.client.get(reverse("espionage:sharing")), "Suspensa pela administração")
        self.assertEqual(self.client.post(reverse("espionage:sharing"), {"on": "1"}).status_code, 403)
        self.client.force_login(admin)
        self.client.post(page, {"action": "sharing_on"})
        self.assertEqual(len(sharing.received(self.b.org, WORLD)), 2)

    def test_an_island_read_by_one_is_new_for_all_but_not_for_who_is_out(self):
        island = {"island_id": "32", "name": "Ilha", "x": 51, "y": 50, "cities": [{"id": "1", "type": "city", "name": "Novo nome", "owner_id": "p1",
                                                                                 "owner_name": "Dono 1", "state": "vacation"}]}
        refresh = "/api/agent/worldintel/islands/refresh/"
        self.assertEqual(self.agent(self.b, refresh, "post", game_account_id=str(self.b.ga.pk), island=island).status_code, 200)
        self.assertEqual(list(WorldDumpCity._base_manager.filter(dump=self.dump).values_list("name", flat=True)), ["Novo nome"])
        self.assertEqual(self.agent(self.c, refresh, "post", game_account_id=str(self.c.ga.pk), island=island).status_code, 404)
        replace = f"/api/agent/world-dumps/{self.dump.pk}/replace-islands/"
        self.assertEqual(self.agent(self.b, replace, "post", islands=[island]).status_code, 200)
        self.assertEqual(self.agent(self.c, replace, "post", islands=[island]).status_code, 404)

    def test_the_owner_turns_it_on_and_nobody_else(self):
        self.client.force_login(self.c.user)
        self.assertContains(self.client.post(reverse("espionage:sharing"), {"on": "1"}), 'aria-checked="true"')
        self.assertEqual(self.known(self.c), [("1", 5), ("1", 6)])
        self.assertContains(self.client.post(reverse("espionage:sharing"), {"on": "0"}), "Desligada")
        Membership.objects.filter(user=self.c.user).update(role="operator")
        self.assertEqual(self.client.post(reverse("espionage:sharing"), {"on": "1"}).status_code, 403)
        self.assertEqual(self.known(self.c), [])

    def test_the_targets_come_with_the_mark_only_when_they_came_from_another(self):
        for who, shared, scout in ((self.a, False, "EspiaoSecreto"), (self.b, True, "")):
            target = raid_targets(who.org, WORLD, min_total=1)["targets"][0]
            self.assertEqual((target["shared"], target["scout"], bool(target["report_pk"]), target["troops"]), (shared, scout, not shared, 7))
