"""N-420: the loot by resource on the Combats page."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Account, GameAccount, Node
from apps.combat.models import CombatReport
from apps.combat.views import loot_by_resource


class LootTests(TestCase):
    def test_adds_up_in_the_order_of_the_game_and_joins_both_names_of_crystal(self):
        rows = loot_by_resource([{"sulfur": 5, "wood": 1000}, {"wood": 500, "crystal": 2}, {"glass": 3, "outro": 9}, None, {}])
        self.assertEqual([(r["label"], r["amount"]) for r in rows], [("Madeira", "1.500"), ("Vinho", "0"), ("Mármore", "0"), ("Cristal", "5"), ("Enxofre", "5")])
        self.assertEqual(loot_by_resource([None, {}, {"gold": 3}]), [])

    def test_the_page_shows_the_total_and_each_combat(self):
        account = Account.objects.create(node=Node.objects.create(name="n"), label="a", email="a@example.com", password_enc="x")
        ga = GameAccount.objects.create(account=account, lobby_account_id=1, name="Ícaro", server_id="s78-br", server_number=78, server_language="br")
        for number, loot in ((1, {"wood": 1200, "wine": 34}), (2, {"wood": 800})):
            CombatReport.objects.create(game_account=ga, combat_id=number, result="victory", finished=True, loot_json=loot, total_loot=sum(loot.values()))
        CombatReport.objects.create(game_account=ga, combat_id=3, result="defeat", finished=True)
        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="pw"))
        page = self.client.get(reverse("combat:list"))
        self.assertEqual([(r["key"], r["amount"]) for r in page.context["tiles"][-1]["loot"]], [("wood", "2.000"), ("wine", "34"), ("marble", "0"), ("glass", "0"), ("sulfur", "0")])
        self.assertContains(page, 'class="cbt-loot"', count=2)
