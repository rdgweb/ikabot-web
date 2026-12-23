"""N-417: the spied stock minus the organization's raids since the reading."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.combat.models import CombatReport
from apps.espionage.models import SpyReport
from apps.game.models import AccountSnapshot
from apps.orgs.models import Organization

from .services.targets import raid_targets

BERLIN = ZoneInfo("Europe/Berlin")
STOCK = {"wood": 300_000, "crystal": 200_000, "wine": 1_000}


class RemainingStockTests(TestCase):
    def setUp(self):
        cache.clear()
        self.node, self.ga = self.character("a", 1)
        self.org = self.ga.account.organization
        self.now = timezone.now()
        self.report = self.spy(5, STOCK, self.now - timedelta(hours=10))

    def character(self, name, number, organization=None, server="s78-br"):
        node = Node.objects.create(name=f"Agente {name}", transport="https")
        extra = {"organization": organization} if organization else {}
        account = Account.objects.create(node=node, label=name, email=f"{name}@example.com", password_enc="x", **extra)
        ga = GameAccount.objects.create(account=account, lobby_account_id=number, name=name, server_id=server,
                                        server_number=78, server_language="br")
        AccountSnapshot.objects.create(account=account, game_account=ga,
                                       cities=[{"id": number, "x": 49, "y": 50, "name": "Porto"}])
        return node, ga

    def spy(self, mission, data, at, rid=""):
        report = SpyReport.objects.create(
            game_account=self.ga, report_id=rid or f"r{mission}", target_city_id="88", target_owner="Teste",
            target_owner_id="42", target_x=50, target_y=50, mission_id=mission, result_status="sucesso", data_json=data,
            expires_at=self.now + timedelta(days=3))
        SpyReport.objects.filter(pk=report.pk).update(created_at=at)
        return report

    def raid(self, number, at, loot, ga=None, saved=None, **extra):
        # the hub keeps the game's clock (Berlin) as if it were its own
        clock = at.astimezone(BERLIN).replace(tzinfo=None)
        combat = CombatReport.objects.create(
            game_account=ga or self.ga, combat_id=number, result="victory", finished=True, target_city_id="88",
            combat_date=timezone.make_aware(clock, timezone.get_default_timezone()),
            loot_json=loot, total_loot=sum(loot.values()), **extra)
        CombatReport.objects.filter(pk=combat.pk).update(created_at=saved or at + timedelta(minutes=2))
        return combat

    def target(self, **kw):
        found = raid_targets(self.org, "s78-br", **{"min_total": 0, **kw})["targets"]
        return found[0] if found else None

    def amounts(self):
        return {r["key"]: r["amount"] for r in self.target()["resources"]}

    def ago(self, hours):
        return self.now - timedelta(hours=hours)

    def intel(self):
        response = self.client.get("/api/agent/espionage/intel/",
                                   {"target_city_id": "88", "game_account_id": str(self.ga.pk)},
                                   HTTP_X_AGENT_TOKEN=self.node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(self.node.pk))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_without_raids_the_card_shows_the_reading(self):
        target = self.target()
        self.assertEqual((target["total"], target["spied"], target["looted"], target["raids"]), (501_000, 501_000, 0, 0))

    def test_raids_of_every_character_are_taken_off_by_resource(self):
        _, other = self.character("b", 2, self.org)
        self.raid(1, self.ago(5), {"wood": 50_000, "glass": 40_000})
        self.raid(2, self.ago(3), {"wood": 10_000, "wine": 5_000}, ga=other)
        self.assertEqual(self.amounts(), {"wood": 240_000, "wine": 0, "marble": 0, "crystal": 160_000, "sulfur": 0})
        target = self.target()
        self.assertEqual({r["key"]: r["looted"] for r in target["resources"]},
                         {"wood": 60_000, "wine": 1_000, "marble": 0, "crystal": 40_000, "sulfur": 0})
        self.assertEqual({r["key"]: (r["share"], r["looted_share"]) for r in target["resources"]},
                         {"wood": (60, 20), "wine": (0, 100), "marble": (0, 0), "crystal": (40, 20), "sulfur": (0, 0)})
        self.assertEqual((target["total"], target["looted"], target["raids"]), (400_000, 101_000, 2))
        self.assertEqual(target["state"], "raided")                  # made in the game: no job of the hub sent it
        self.assertEqual(SpyReport.objects.get(pk=self.report.pk).data_json, STOCK)

    def test_only_raids_after_the_reading_by_the_real_clock(self):
        self.raid(1, self.ago(11), {"wood": 50_000})          # five hours "ahead" on the game's clock
        self.raid(2, self.ago(20), {"wood": 50_000}, saved=self.ago(1))     # collected late
        self.assertEqual(self.target()["looted"], 0)
        self.raid(3, self.ago(0.1), {"wood": 50_000})         # just now, still "in the future" as stored
        self.assertEqual(self.target()["looted"], 50_000)

    def test_a_raid_between_the_spying_and_its_collection_counts(self):
        seen = self.ago(14).astimezone(BERLIN).strftime("%d.%m.%Y %H:%M:%S")
        SpyReport.objects.filter(pk=self.report.pk).update(date_str=seen)
        self.raid(1, self.ago(12), {"wood": 50_000})
        self.assertEqual(self.target()["looted"], 50_000)

    def test_a_new_reading_starts_over(self):
        self.raid(1, self.ago(5), {"wood": 50_000})
        self.spy(5, {"wood": 280_000}, self.ago(1), "novo")
        target = self.target()
        self.assertEqual((target["total"], target["looted"]), (280_000, 0))

    def test_other_organization_server_or_owner_stay_out(self):
        _, stranger = self.character("c", 3, Organization.objects.create(name="Outra", slug="outra"))
        _, far = self.character("d", 4, self.org, server="s590-en")
        self.raid(1, self.ago(5), {"wood": 50_000}, ga=stranger)
        self.raid(2, self.ago(5), {"wood": 50_000}, ga=far)
        self.raid(3, self.ago(5), {"wood": 50_000}, target_owner_id="77")
        self.assertEqual(self.target()["looted"], 0)

    def test_the_minimum_looks_at_what_is_left(self):
        self.raid(1, self.ago(5), {"wood": 250_000, "glass": 150_000})
        self.assertIsNone(self.target(min_total=200_000))
        self.assertEqual(self.target(min_total=100_000)["total"], 101_000)

    def test_the_agent_gets_the_reading_and_what_is_left(self):
        self.raid(1, self.ago(5), {"wood": 50_000, "glass": 40_000})
        data = self.intel()
        self.assertEqual(data["resources"], STOCK)
        self.assertEqual(data["remaining"], {"wood": 250_000, "wine": 1_000, "marble": 0, "crystal": 160_000, "sulfur": 0})

    def test_the_rich_target_notice_uses_what_is_left(self):
        for mission in (6, 26):
            self.spy(mission, {}, self.ago(9))

        def scan():
            response = self.client.post("/api/agent/espionage/scan-raid-alerts/", {
                "game_account_id": str(self.ga.pk), "threshold": 200_000}, content_type="application/json",
                HTTP_X_AGENT_TOKEN=self.node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(self.node.pk))
            self.assertEqual(response.status_code, 200, response.content)
            return response.json()

        self.raid(1, self.ago(5), {"wood": 250_000, "glass": 150_000})
        self.assertEqual((scan()["skipped"], scan()["refresh_needed"]), (1, []))
        CombatReport.objects.all().delete()
        self.assertEqual(len(scan()["refresh_needed"]), 1)
