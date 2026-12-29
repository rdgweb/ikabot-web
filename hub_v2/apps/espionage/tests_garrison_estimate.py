from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.combat.models import CombatReport
from apps.espionage.models import SpyReport
from apps.espionage.services.validity import DEFAULTS, ttl_hours
from apps.settings_app.models import AppSetting
from apps.telegram.api.webhook import _prepare_raid
from apps.worldintel.services.targets import raid_targets


class EstimateTests(TestCase):
    def setUp(self):
        node = Node.objects.create(name="Agente", transport="https")
        account = Account.objects.create(node=node, label="A", email="a@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=account, name="Greed", lobby_account_id=1,
            server_id="s78-br", server_number=78, server_language="br")
        self.org = account.organization
        self.target = dict(game_account=self.ga, target_city_id="23968", target_owner="Mary Jane",
                           target_city_name="Manitoba")
        self.spy = dict(**self.target, result_status="Sucesso", expires_at=timezone.now()+timedelta(days=2))
        SpyReport.objects.create(**self.spy, report_id="1", mission_id=5, data_json={"wood":500000})
        self.data = {"troops_data":[
            {"category":"Terrestres","units":[{"name":"Hoplita","count":24},{"name":"Morteiro","count":7}]},
            {"category":"Navais","category_type":"naval","units":[{"name":"Trireme","count":3}]},
        ]}
        self.report = SpyReport.objects.create(**self.spy, report_id="2", mission_id=6, data_json=self.data)
        SpyReport.objects.filter(pk=self.report.pk).update(created_at=timezone.now()-timedelta(hours=14))

    def battle(self, number=557751, **other):
        info = dict(**self.target, combat_type="naval", result="victory", finished=True,
                    combat_date=timezone.now()-timedelta(hours=1), defender_name="Mary Jane",
                    defender_losses={"210":3})
        return CombatReport.objects.create(combat_id=number, **{**info, **other})

    def row(self):
        return raid_targets(self.org, self.ga.server_id, min_total=1)["targets"][0]

    def plan(self):
        ok, result = _prepare_raid("23968", "2435", str(self.ga.pk), "98022")
        self.assertTrue(ok, result)
        return result[1]

    def test_units_are_listed_by_side_and_an_unspied_city_is_not_undefended(self):
        row = self.row()
        self.assertEqual([(u["name"], u["count"], u["naval"]) for u in row["units"]],
                         [("Hoplita", 24, False), ("Morteiro", 7, False), ("Trireme", 3, True)])
        self.assertTrue(row["units"][0]["icon"].endswith("hoplita.png"))
        self.report.delete()
        self.assertIsNone(self.row()["garrison_at"])
        only = raid_targets(self.org, self.ga.server_id, min_total=1, only_undefended=True)["targets"]
        self.assertEqual(only, [])

    def test_only_fully_identified_fleet_can_be_used_for_synchronization(self):
        self.data["troops_data"][1]["units"] = [{"name": "Lancha Rápida", "count": 1},
                                               {"name": "Porta-balões", "count": 1}]
        self.report.save(update_fields=["data_json"])
        self.assertEqual(self.plan()["observed_fleet"], {"218": 1, "219": 1})
        self.data["troops_data"][1]["units"].append({"name": "Desconhecido", "count": 1})
        self.report.save(update_fields=["data_json"])
        self.assertNotIn("observed_fleet", self.plan())

    def test_mary_jane_naval_result_keeps_land_defenders(self):
        self.assertTrue(self.plan()["needs_blockade"])
        self.battle()
        self.assertEqual((self.row()["troops"], self.row()["ships"]), (31, 0))
        self.assertEqual(self.row()["defense_changes"], "Trireme 3 → 0")
        self.assertFalse(self.plan()["needs_blockade"])
        self.assertEqual(self.plan()["enemy_units"], {303:24, 305:7})
        self.report.refresh_from_db()
        self.assertEqual(self.report.data_json, self.data)

    def test_partial_losses_new_spying_and_no_double_counting(self):
        self.battle(defender_losses={"210":2})
        self.battle(2, combat_type="land", defender_losses={"303":8, "305":50, "210":1})
        self.assertEqual((self.row()["troops"], self.row()["ships"]), (16, 1))
        self.assertTrue(self.plan()["needs_blockade"])
        SpyReport.objects.create(**self.spy, report_id="3", mission_id=6, data_json=self.data)
        self.assertEqual((self.row()["troops"], self.row()["ships"]), (31, 3))

    def test_unrelated_or_unfinished_combat_never_clears_a_port(self):
        self.battle(1, finished=False)
        self.battle(2, defender_name="Outro")
        self.battle(3, defender_name="Mary Jane, Aliado")
        self.battle(4, target_city_id="999")
        self.battle(5, combat_date=timezone.now()-timedelta(days=2))
        self.battle(6, defender_losses={}, attacker_losses={"210":3})
        self.assertEqual(self.row()["ships"], 3)
        self.assertTrue(self.plan()["needs_blockade"])

    def test_settings_apply_to_new_reports_only(self):
        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="pw"))
        page = self.client.get(reverse("settings_app:list"))
        for field in DEFAULTS:
            self.assertContains(page, f'name="{field}"')
        url = reverse("settings_app:spy-intel-save")
        self.client.post(url, dict(DEFAULTS, spy_ttl_stock_rich_hours=240, spy_ttl_garrison_hours=0))
        self.assertFalse(AppSetting.objects.filter(key="spy_ttl_stock_rich_hours", value="240").exists())
        self.client.post(url, dict(DEFAULTS, spy_ttl_stock_rich_hours=240, spy_ttl_garrison_hours=144))
        self.assertEqual(ttl_hours(5, {"wood":200000}, True), 240)
        self.assertEqual(ttl_hours(6, {}, True), 144)
        self.report.refresh_from_db()
        self.assertEqual(self.report.expires_at, self.spy["expires_at"])

    def test_only_matching_owner_world_and_valid_reading(self):
        other = GameAccount.objects.create(account=self.ga.account, name="Greed", lobby_account_id=2,
            server_id="s79-br", server_number=79, server_language="br")
        self.battle(1, game_account=other)
        SpyReport.objects.filter(pk=self.report.pk).update(target_owner_id="102727")
        self.battle(2, target_owner_id="101")
        self.assertEqual(self.row()["ships"], 3)
        self.battle(3, target_owner_id="102727")
        self.assertEqual(self.row()["ships"], 0)
        SpyReport.objects.filter(pk=self.report.pk).update(expires_at=timezone.now()-timedelta(minutes=1))
        self.assertFalse(self.row()["defense_changes"])
        self.assertTrue(self.plan()["needs_blockade"])
