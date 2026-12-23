"""N-407: the surplus at the city with a Black Market (and the ships elsewhere), presets that start little by little,
and a lobby that works in one account only."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.accounts.services.discover_service import HELD_TEXT, sync_game_accounts
from apps.game.models import AccountSnapshot
from apps.notifications.models import Notification
from apps.orgs.models import Membership, Organization
from apps.profiles.models import Preset, PresetAction, PresetGameAccount
from apps.profiles.services import execute_preset

from .models import Job, JobLog
from .services.training import create_training_jobs, drop_account_cities, split_by_kind

HOPLITE, TRIREME = "303", "210"
CITIES = [{"id": 1, "has_barracks": True, "has_shipyard": True, "troops": {"a": 9}},
          {"id": 2, "has_black_market": True, "troops": {"a": 2}}, {"id": 3, "has_black_market": True, "troops": {"a": 5}}]


class _Setup(TestCase):
    def setUp(self):
        self.node = Node.objects.create(name="agente", transport="https", agent_version="0.13.0")
        self.account = Account.objects.create(node=self.node, label="Conta", email="c@example.com", password_enc="x")

    def character(self, n):
        ga = GameAccount.objects.create(account=self.account, lobby_account_id=n, server_id="s78-br", server_language="br",
                                        server_number=78, name=f"J{n}")
        AccountSnapshot.objects.create(account=self.account, game_account=ga, base_snapshot={}, military={}, cities=[
            {"id": n * 10, "name": "Porto", "buildings": [{"building": b, "position": i, "level": 5}
                                                          for i, b in enumerate(("barracks", "shipyard"))]}])
        return ga


class SurplusTests(_Setup):
    REQUEST = {"mode": "maintain", "maintain_scope": "selected_uniform", "city_ids": ["1"], "surplus_mode": "gather",
               "consolidate_city_id": "black_market", "target_garrison": {HOPLITE: 10, TRIREME: 2}}

    def test_the_ships_go_to_their_own_city(self):
        parts = split_by_kind({**self.REQUEST, "consolidate_fleet_city_id": "1"})
        self.assertEqual([p["consolidate_city_id"] for p in parts], ["black_market", "1"])
        self.assertEqual([p["consolidate_city_id"] for p in split_by_kind(self.REQUEST)], ["black_market"] * 2)

    def targets(self, cities):
        Job.objects.all().delete()
        create_training_jobs(self.character(Job.objects.count() + GameAccount.objects.count() + 1), self.REQUEST, cities)
        return [(i.get("consolidate_city_id"), i["surplus_mode"]) for i in
                (json.loads(j.inputs_json) for j in Job.objects.filter(action_code=1005))]

    def test_an_older_agent_gets_the_city_itself(self):
        self.assertEqual(self.targets(CITIES), [("black_market", "gather")] * 2)
        self.node.agent_version = "0.12.3"
        self.node.save()
        self.account.refresh_from_db()
        self.assertEqual(self.targets(CITIES), [("3", "gather")] * 2)
        self.assertEqual(self.targets(CITIES[:1]), [(None, "keep")] * 2)

    def test_a_preset_never_keeps_a_city_of_one_account(self):
        self.assertEqual(drop_account_cities({"consolidate_city_id": "black_market", "consolidate_fleet_city_id": "7", "mode": "x"}),
                         {"consolidate_city_id": "black_market", "mode": "x"})


class PresetStartsTests(_Setup):
    def run_preset(self, accounts, *actions):
        preset = Preset.objects.create(name=f"Aos poucos {Preset.objects.count()}")
        for ga in accounts:
            PresetGameAccount.objects.create(preset=preset, game_account=ga)
        for order, (code, inputs) in enumerate(actions, 1):
            PresetAction.objects.create(preset=preset, order=order, action_code=code, inputs_json=json.dumps(inputs))
        report = {}
        before = timezone.now()
        execute_preset(preset, report=report)
        return report, before

    def test_one_account_after_the_other_and_every_job_of_an_account_together(self):
        accounts = [self.character(n) for n in (1, 2, 3)]
        report, before = self.run_preset(accounts, (100, {}), (1005, {"mode": "maintain", "preset_cities": "all",
                                                                    "target_garrison": {HOPLITE: 5}}))
        starts = {}
        for job in Job.objects.all():
            starts.setdefault(job.game_account_id, set()).add(job.scheduled_for if job.status == "scheduled" else None)
        self.assertEqual(Job.objects.count(), 6)
        self.assertTrue(all(len(when) == 1 for when in starts.values()), starts)
        times = sorted(when.pop() or before for when in starts.values())
        for earlier, later in zip(times, times[1:]):
            self.assertTrue(timedelta(seconds=19) <= later - earlier <= timedelta(seconds=62), later - earlier)
        self.assertTrue(40 <= report["last_start"] <= 120)

    def test_an_account_with_nothing_to_create_takes_no_turn(self):
        accounts = [self.character(n) for n in (1, 2)]
        self.run_preset(accounts[:1], (100, {}))
        report, _ = self.run_preset(accounts, (100, {}))
        self.assertEqual(report["last_start"], 0)
        self.assertEqual(Job.objects.filter(game_account=accounts[1]).get().status, "queued")


def character(lobby, server, name):
    return {"lobby_account_id": lobby, "server_id": f"s{server}-br", "server_language": "br", "server_number": server, "name": name}


class OneAccountPerLobbyTests(TestCase):
    LOBBY = [character(5, 78, "Heitor"), character(6, 81, "Pandora")]

    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "x")
        self.first, self.second = (self.lobby(name) for name in ("Norte", "Sul"))
        sync_game_accounts(str(self.first.pk), self.LOBBY)

    def lobby(self, name):
        org = Organization.objects.create(name=name, slug=name.lower())
        user = get_user_model()(username=name.lower(), email=f"{name}@example.com".lower())
        user._own_organization = True
        user.save()
        Membership.objects.create(organization=org, user=user, role=Membership.OWNER)
        node = Node.objects.create(name=name, organization=org)
        return Account.objects.create(node=node, label=f"Conta {name}", email=f"{name}@example.com", password_enc="x", organization=org)

    def enter(self, account):
        self.client.force_login(get_user_model().objects.get(username=account.organization.name.lower()))

    def state(self, account):
        return {(ga.active, ga.in_use_elsewhere) for ga in GameAccount._base_manager.filter(account=account)}

    def discover(self, account, found=None):
        job = Job.objects.create(account=account, node=account.node, action_code=101, status="running")
        sync_game_accounts(str(account.pk), found or self.LOBBY)
        return job

    def test_the_second_one_stays_paused_and_only_the_administrator_knows(self):
        job = self.discover(self.second)
        self.assertEqual((self.state(self.first), self.state(self.second)), ({(True, False)}, {(False, True)}))
        self.assertEqual(JobLog.objects.get(job=job, level="warn").message, HELD_TEXT)
        self.discover(self.second)
        notice = Notification.objects.get(kind="duplicate_account")       # one for the account, told once
        self.assertEqual(notice.user, self.admin)
        self.assertIn("Norte", notice.body)
        self.enter(self.second)
        page = self.client.get("/organizacao/subcontas/").content.decode()
        self.assertEqual(page.count(HELD_TEXT), 1)
        self.assertNotIn("Norte", page)

    def test_a_character_paused_there_or_created_later_is_not_a_way_in(self):
        GameAccount._base_manager.filter(account=self.first, name="Pandora").update(active=False)
        self.discover(self.second)
        self.discover(self.second, [*self.LOBBY, character(7, 90, "Novo")])
        self.assertEqual(self.state(self.second), {(False, True)})
        self.discover(self.first, [*self.LOBBY, character(7, 90, "Novo")])
        self.assertTrue(GameAccount._base_manager.get(account=self.first, name="Novo").active)

    def test_it_cannot_be_turned_on_until_the_other_lets_go(self):
        self.discover(self.second)
        held = GameAccount._base_manager.filter(account=self.second).first()
        self.enter(self.second)
        self.client.post("/organizacao/subcontas/", {"world": str(held.pk)})
        self.client.post(f"/accounts/game-account/{held.pk}/toggle/")
        self.assertEqual(self.state(self.second), {(False, True)})
        Account.objects.filter(pk=self.first.pk).update(active=False)
        self.client.post("/organizacao/subcontas/", {"world": str(held.pk)})
        self.assertEqual(self.state(self.second), {(True, False), (False, False)})

    def test_an_account_that_was_off_does_not_come_back_over_the_other(self):
        Account.objects.filter(pk=self.first.pk).update(active=False)
        self.discover(self.second)
        self.assertEqual(self.state(self.second), {(True, False)})
        self.enter(self.first)
        self.client.post(f"/accounts/{self.first.pk}/toggle/")
        self.assertFalse(Account._base_manager.get(pk=self.first.pk).active)
