"""N-412: messages, friends, "Atualizar agora", and a friend is never a target. N-414: refreshing an island of the shared map."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.diplomacy import inbox, interactions
from apps.diplomacy.models import DiplomacyMessage, DiplomacyReply, FriendsSnapshot
from apps.espionage.models import SpyReport
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs import scope
from apps.orgs.models import Organization
from apps.orgs.services import default_organization
from django.contrib.auth import get_user_model
from apps.worldintel.models import PlayerMark, WorldDump, WorldDumpCity, WorldDumpIsland
from apps.worldintel.services import marks
from apps.worldintel.services.targets import piracy_overview, raid_targets


def friend(identifier, name, **more):
    return {"id": str(identifier), "name": name, "ally": "ILIO", "position": 1, "state": 1, "last_click": 0,
            "vacation": False, "inactive": False, "banned": False, **more}


class Base(TestCase):
    def setUp(self):
        self.org = default_organization()
        token = scope.activate(self.org)
        self.addCleanup(scope.deactivate, token)
        self.node, self.key = self.new_node("n412")
        self.account = Account.objects.create(node=self.node, label="Lobby", email="t@example.com")
        self.ga = self.character("Aquiles", 1)
        self.other = self.character("Navegante", 2)
        self.user = get_user_model().objects.create_superuser("dono", "dono@example.com", "x")
        self.client.force_login(self.user)
        self.dump = WorldDump.objects.create(account=self.account, game_account=self.ga, status="complete", captured_at=timezone.now())
        isle = WorldDumpIsland.objects.create(dump=self.dump, island_id="4494", x=86, y=88, resource_type=1, city_count=2)
        for pos, (cid, owner, name) in enumerate([("9001", "501", "Heitor"), ("9002", "777", "Rival")]):
            WorldDumpCity.objects.create(dump=self.dump, island=isle, position=pos, game_city_id=cid, type="city", name=f"C{cid}",
                                         owner_id=owner, owner_name=name, actions_json={"piracy_raid": 1})

    def new_node(self, name, version="0.16.0"):
        node = Node.objects.create(name=name, transport="https", agent_version=version, agent_last_seen_at=timezone.now())
        return node, (node, node.new_agent_token)

    def character(self, name, identifier, account=None, server="s78-br"):
        ga = GameAccount.objects.create(account=account or self.account, name=name, lobby_account_id=identifier, server_id=server,
                                        server_language="br", server_number=int(server[1:3]))
        AccountSnapshot.objects.create(account=ga.account, game_account=ga, cities=[{"id": 100 + identifier, "name": "Casa", "x": 1, "y": 1}])
        return ga

    def befriend(self, *friends, ga=None):
        inbox.save_friends(ga or self.ga, list(friends))

    def api(self, path, data, key=None, method="post"):
        return getattr(self.client, method)(path, data if method == "get" else json.dumps(data), content_type="application/json",
                                            HTTP_X_AGENT_TOKEN=(key or self.key)[1], HTTP_X_AGENT_NODE_ID=str((key or self.key)[0].pk))


class ReadingTests(Base):
    def post(self, messages=(), **more):
        return self.api("/api/agent/diplomacy/messages/", {"game_account_id": str(self.ga.pk), "messages": list(messages), **more})

    def test_friends_come_with_the_messages_and_absent_means_not_read(self):
        self.assertEqual(self.post(friends=[friend(501, "Heitor")]).status_code, 200)
        self.assertEqual(self.post().status_code, 200)                                            # an agent that does not read them
        self.assertEqual(FriendsSnapshot.objects.get().friends[0]["name"], "Heitor")
        self.post(friends=[])
        self.assertEqual(FriendsSnapshot.objects.get().friends, [])

    def test_a_reading_with_only_friends_keeps_the_box_as_it_was(self):
        message = {"game_msg_id": "7", "sender": "Heitor", "subject": "Mensagem", "body": "Texto inteiro", "receiver_id": "501"}
        self.post([message])
        self.post(friends=[friend(501, "Heitor")])
        self.assertTrue(DiplomacyMessage.objects.get().in_inbox)
        self.post([{**message, "body": ""}])
        self.assertEqual(DiplomacyMessage.objects.get().body, "Texto inteiro")

    def test_page_shows_the_whole_message_and_sends_by_job(self):
        text = "linha um\n" + "palavra " * 200 + "FIM"
        self.post([{"game_msg_id": "7", "sender": "Heitor", "subject": "Mensagem", "body": text, "receiver_id": "501", "reply_to": "7"}])
        message = DiplomacyMessage.objects.get()
        self.assertContains(self.client.get(reverse("diplomacy:inbox")), "Heitor")
        self.assertContains(self.client.get(reverse("diplomacy:mail-pane"), {"m": str(message.pk)}), "FIM")
        inbox.send(self.ga, "501", "Olá", self.user, reply_to="7")
        job = Job.objects.get(action_code=31)
        self.assertEqual(json.loads(job.inputs_json)["receiver_id"], 501)
        self.assertEqual(DiplomacyReply.objects.get().job_id, job.pk)
        with self.assertRaises(ValueError):
            inbox.send(self.ga, "501", "Olá", self.user)                                          # twice in a row


    def test_older_messages_open_the_whole_page_and_not_inside_the_list(self):
        for n in range(inbox.PAGE + 5):
            DiplomacyMessage.objects.create(game_account=self.ga, game_msg_id=str(n), sender=f"Jogador {n}", subject="Mensagem", body="x",
                                            receiver_id=str(1000 + n), kind="message", sent_at=timezone.now() - timedelta(hours=n))
        page = self.client.get(reverse("diplomacy:inbox"))
        self.assertContains(page, 'hx-target="#page-content" hx-push-url="true" href="/diplomacy/?&amp;p=2">Mais antigas')     # the list has its own target
        self.assertContains(self.client.get(reverse("diplomacy:inbox"), {"p": 2}), "Mais novas")


class FriendsPageTests(Base):
    def test_one_piece_per_player_and_one_block_per_world(self):
        far = self.character("Argonauta", 3, server="s61-br")
        self.befriend(friend(501, "Heitor"))
        self.befriend(friend(501, "Heitor"), friend(502, "Pátroclo", vacation=True), ga=self.other)
        self.befriend(friend(501, "Heitor"), ga=far)                                              # another person: ids are per world
        data = inbox.friends(self.org)
        self.assertEqual([(b["server"], len(b["friends"])) for b in data["blocks"]], [("s78-br", 2), ("s61-br", 1)])
        heitor = data["blocks"][0]["friends"][0]
        self.assertEqual({ga.name for ga in heitor["of"]}, {"Aquiles", "Navegante"})
        self.assertEqual(heitor["cities"][0]["name"], "C9001")
        page = self.client.get(reverse("diplomacy:friends"))
        self.assertContains(page, "Pátroclo")
        self.assertNotContains(page, "Ver alvo")
        self.assertNotContains(page, "Nos Alvos")

    def refresh(self, **data):
        return self.client.post(reverse("diplomacy:friends"), {"lista": "1", **data}, HTTP_HX_REQUEST="true")

    def test_refresh_brings_the_loop_forward_and_makes_one_reading_for_the_rest(self):
        loop = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=30, status="scheduled",
                                  scheduled_for=timezone.now() + timedelta(hours=5), inputs_json='{"city_id": "101", "interval_minutes": 60}')
        answer = self.refresh()
        self.assertIn("2 contas ser", json.loads(answer["HX-Trigger"])["toast"]["message"])
        loop.refresh_from_db()
        self.assertLess(loop.scheduled_for, timezone.now() + timedelta(minutes=2))
        self.assertNotIn("once", loop.inputs_json)                                                # the loop stays a loop
        single = Job.objects.get(game_account=self.other, action_code=30)
        self.assertEqual((json.loads(single.inputs_json)["once"], json.loads(single.inputs_json)["city_id"]), (True, "102"))
        self.assertNotEqual(single.scheduled_for, loop.scheduled_for)                             # one login after another
        self.assertContains(answer, "Lendo 1 conta")
        self.refresh()
        self.assertEqual(Job.objects.filter(action_code=30).count(), 2)                           # clicking again piles nothing up

    def test_refresh_leaves_out_old_agents_and_fresh_readings(self):
        Node.objects.filter(pk=self.node.pk).update(agent_version="0.15.0")
        self.befriend(friend(501, "Heitor"))
        self.assertEqual(inbox.refresh("", self.user), {"asked": 0, "fresh": 1, "old": 1, "away": 0})
        self.assertFalse(Job.objects.filter(action_code=30).exists())

    def test_who_may_not_manage_does_not_refresh(self):
        with patch("apps.diplomacy.views._can_manage", return_value=False):
            self.assertEqual(self.refresh().status_code, 403)


class NeverATargetTests(Base):
    def report(self, city, owner_id, owner):
        return SpyReport.objects.create(game_account=self.ga, report_id=f"r{city}", target_city_id=city, target_city_name=f"C{city}",
                                        target_owner_id=owner_id, target_owner=owner, target_x=86, target_y=88, mission_id=5, result_status="sucesso",
                                        data_json={"wood": 900000}, expires_at=timezone.now() + timedelta(days=1))

    def test_leaves_the_targets_at_once_and_comes_back_when_the_friendship_ends(self):
        self.report("9001", "501", "Heitor"), self.report("9002", "777", "Rival")
        url = reverse("worldintel:targets") + "?view=raid"
        names = lambda: {t["owner"] for t in raid_targets(self.org, "s78-br", min_total=0)["targets"]}  # noqa: E731
        self.assertEqual(names(), {"Heitor", "Rival"})
        self.assertContains(self.client.get(url), "C9001")
        self.befriend(friend(501, "Heitor"), ga=self.other)                                       # a friend of any character
        self.assertEqual(names(), {"Rival"})
        self.assertNotContains(self.client.get(url), "C9001")                                     # the kept list was thrown away
        self.befriend(ga=self.other)
        self.assertEqual(names(), {"Heitor", "Rival"})

    def test_same_id_in_another_world_or_organization_is_somebody_else(self):
        self.befriend(friend(501, "Heitor"), ga=self.character("Argonauta", 3, server="s61-br"))
        self.assertEqual(marks.friends(self.org, "s78-br"), (set(), set()))
        stranger = Organization.objects.create(name="Outra", slug="outra")
        self.befriend(friend(501, "Heitor"))
        self.assertEqual(marks.friends(stranger, "s78-br"), (set(), set()))
        self.assertEqual(marks.friends(None, "s78-br"), (set(), set()))

    def test_no_raid_or_spy_job_against_a_friend(self):
        from apps.telegram.api.webhook import _create_raid_job
        self.befriend(friend(501, "Heitor"))
        ok, why = _create_raid_job("9001", "4494", str(self.ga.pk), "101")
        self.assertEqual((ok, "Heitor" in why), (False, True))
        for action in (15, 1008):
            page = self.client.post(reverse("jobs:job-submit"), {
                "action_code": action, "game_account": str(self.ga.pk), "target_owner_id": "501", "target_owner": "Heitor",
                "target_city_id": "9001", "source_city_id": "101", "city_id": "101", "island_id": "4494", "mission_id": "5", "agents": "1"})
            self.assertContains(page, "não pode ser alvo")
        self.assertFalse(Job.objects.filter(action_code__in=(15, 1008)).exists())

    def test_the_city_read_now_wins_over_what_the_form_says(self):
        self.befriend(friend(501, "Heitor"))
        self.assertEqual(marks.friend_target(self.ga, city_id="9002", owner_id="501"), "")        # the city changed hands
        self.assertEqual(marks.friend_target(self.ga, city_id="9001", owner_id="777"), "Heitor")

    def test_a_queue_drops_who_became_a_friend(self):
        from apps.worldintel.services.raid_queue import _drop_reason
        self.report("9001", "501", "Heitor")
        self.befriend(friend(501, "Heitor"))
        self.assertIn("amigo", _drop_reason(self.ga, {"city": "9001", "island": "4494", "owner": "501", "source": "101"}))

    def test_agents_leave_friends_alone(self):
        PlayerMark.objects.create(organization=self.org, server_id="s78-br", kind="pirate_target", owner_id="501", owner_name="Heitor")
        PlayerMark.objects.create(organization=self.org, server_id="s78-br", kind="pirate_target", owner_id="777", owner_name="Rival")
        self.befriend(friend(501, "Heitor"))
        answer = self.api("/api/agent/worldintel/player-marks/", {"game_account_id": str(self.ga.pk)}, method="get").json()
        self.assertEqual(answer, {"multi": ["heitor"], "pirate_target": ["Rival"]})
        self.assertEqual([p["name"] for p in piracy_overview(self.org, "s78-br")["picked"]], ["Rival"])
        spies = self.api("/api/agent/worldintel/spy-targets/", {"game_account_id": str(self.ga.pk), "account_id": str(self.account.pk),
                                                               "only_inactive": "0"}, method="get")
        self.assertEqual({c["game_city_id"] for c in spies.json()["targets"]}, {"9002"})

    def test_only_an_attack_is_refused(self):
        self.befriend(friend(501, "Heitor"))
        self.assertTrue(interactions.check_many(self.ga, cities=["9001"])["9001"].ok)              # trade, troops, goods
        verdict = interactions.check_many(self.ga, cities=["9001"], attack=True)["9001"]
        self.assertEqual((verdict.ok, verdict.code), (False, "friend"))
        answer = self.api("/api/agent/interactions/check/", {"game_account_id": str(self.ga.pk), "city_ids": ["9001", "9002"], "purpose": "attack"})
        self.assertEqual({k: v["ok"] for k, v in answer.json()["verdicts"].items()}, {"9001": False, "9002": True})

    def test_player_and_city_pages_offer_no_attack(self):
        url = reverse("worldintel:player-detail") + f"?owner_id=501&dump={self.dump.pk}"
        self.assertContains(self.client.get(url), 'title="Roubar"')
        self.befriend(friend(501, "Heitor"))
        page = self.client.get(url)
        self.assertNotContains(page, 'title="Roubar"')
        self.assertContains(page, "Amigo")


class SharedMapTests(Base):
    """177d2c75: the newest map of the world was read by a character of another node of the same organization."""
    ISLAND = {"islands": [{"island_id": "4494", "x": 86, "y": 88, "resource_type": 1, "cities": []}]}

    def refresh(self, key):
        return self.api(f"/api/agent/world-dumps/{self.dump.pk}/replace-islands/", self.ISLAND, key=key).status_code

    def test_a_node_that_plays_the_world_refreshes_the_island(self):
        node, key = self.new_node("vizinho")
        self.assertEqual(self.refresh(key), 404)                                                  # plays nothing there
        account = Account.objects.create(node=node, label="B", email="b@example.com")
        self.character("Longe", 4, account, "s61-br")
        self.assertEqual(self.refresh(key), 404)                                                  # another world
        self.character("Perto", 5, account)
        self.assertEqual(self.refresh(key), 200)
        self.assertEqual(self.api(f"/api/agent/world-dumps/{self.dump.pk}/append/", self.ISLAND, key=key).status_code, 404)

    def test_another_organization_never_does(self):
        stranger = Organization.objects.create(name="Outra", slug="outra")
        node = Node._base_manager.create(name="fora", organization=stranger, transport="https", agent_version="0.16.0")
        key = (node, node.new_agent_token)
        account = Account._base_manager.create(node=node, organization=stranger, label="C", email="c@example.com")
        GameAccount._base_manager.create(account=account, name="Alheio", lobby_account_id=9, server_id="s78-br", server_language="br", server_number=78)
        self.assertEqual(self.refresh(key), 404)
        self.assertEqual(WorldDumpCity.objects.filter(dump=self.dump).count(), 2)
