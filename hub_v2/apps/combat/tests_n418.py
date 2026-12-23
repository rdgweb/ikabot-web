"""N-418: a combat keeps the real moment of the fight, not the game's clock read as the hub's."""
from datetime import datetime, timedelta, timezone as dt
from importlib import import_module
from zoneinfo import ZoneInfo

from django.apps import apps
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.espionage.models import SpyReport
from apps.espionage.services.garrison import adjusted_garrisons

from .models import BattleIntel, CombatReport

BERLIN = ZoneInfo("Europe/Berlin")


class CombatClockTests(TestCase):
    def setUp(self):
        self.node = Node.objects.create(name="Agente", transport="https")
        account = Account.objects.create(node=self.node, label="A", email="a@example.com", password_enc="x")
        self.org = account.organization
        self.ga = GameAccount.objects.create(account=account, lobby_account_id=1, name="A", server_id="s78-br",
                                             server_number=78, server_language="br")

    def deliver(self, text, **extra):
        response = self.client.post("/api/agent/combat/reports/", {
            "game_account_id": str(self.ga.pk), "combat_id": 7, "result": "victory", "target_city_id": "88",
            "combat_date": text, **extra}, content_type="application/json",
            HTTP_X_AGENT_TOKEN=self.node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(self.node.pk))
        self.assertIn(response.status_code, (200, 201), response.content)
        return CombatReport.objects.get(combat_id=7)

    def test_the_game_clock_is_converted_in_winter_and_summer(self):
        self.assertEqual(self.deliver("23.12.2026 21:08:00").combat_date, datetime(2026, 12, 23, 20, 8, tzinfo=dt.utc))
        self.assertEqual(self.deliver("23.06.2026 21:08:00").combat_date, datetime(2026, 6, 23, 19, 8, tzinfo=dt.utc))

    def test_losses_count_as_soon_as_the_combat_is_known(self):
        now = timezone.now()
        spy = SpyReport.objects.create(
            game_account=self.ga, report_id="g", target_city_id="88", target_owner="Teste", mission_id=6,
            result_status="sucesso", expires_at=now + timedelta(days=2),
            data_json={"troops_data": [{"category": "Terrestres", "units": [{"name": "Lanceiro", "count": 100}]}]})
        SpyReport.objects.filter(pk=spy.pk).update(created_at=now - timedelta(hours=3))
        spy.refresh_from_db()

        def fight(ago):
            clock = (now - ago).astimezone(BERLIN).strftime("%d.%m.%Y %H:%M:%S")
            self.deliver(clock, defender_losses={"315": 60})
            CombatReport.objects.update(finished=True, defender_name="Teste", combat_type="land",
                                        defender_losses={"315": 60})
            return adjusted_garrisons(self.org, "s78-br", {"88": spy})["88"][1]

        self.assertEqual(fight(timedelta(minutes=5)), "Lanceiro 100 → 40")
        self.assertEqual(fight(timedelta(hours=4)), "")                   # before the spying: already in the reading

    @override_settings(TIME_ZONE="America/Cuiaba")
    def test_the_kept_combats_are_moved_once_and_can_be_put_back(self):
        timezone.get_default_timezone.cache_clear()
        self.addCleanup(timezone.get_default_timezone.cache_clear)
        kept = {1: datetime(2026, 12, 24, 1, 8, tzinfo=dt.utc), 2: datetime(2026, 6, 24, 1, 8, tzinfo=dt.utc), 3: None}
        for number, moment in kept.items():
            CombatReport.objects.create(combat_id=number, result="victory", combat_date=moment)
        BattleIntel.objects.create(server_id="s78-br", seen_at=kept[1])
        migration = import_module("apps.combat.migrations.0008_combat_date_real_time")

        def dates():
            return dict(CombatReport.objects.values_list("combat_id", "combat_date"))

        migration.forward(apps, None)
        self.assertEqual(dates(), {1: datetime(2026, 12, 23, 20, 8, tzinfo=dt.utc),
                                   2: datetime(2026, 6, 23, 19, 8, tzinfo=dt.utc), 3: None})
        self.assertEqual(BattleIntel.objects.get().seen_at, datetime(2026, 12, 23, 20, 8, tzinfo=dt.utc))
        migration.backward(apps, None)
        self.assertEqual(dates(), kept)
