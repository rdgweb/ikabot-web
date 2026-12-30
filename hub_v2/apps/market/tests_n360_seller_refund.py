"""N-360: a seller of the general market that does not deliver -- the game gives the gold back and the ships come back
empty. The purchase is "Devolvida pelo vendedor": the order buys that amount again, the seller stays out for a few
hours, and what is ours already is taken off the listings so two orders do not buy the same lot. Also the general
market page: the "Visto" cell keeps the table's shape and "Comprar com" lists each account's cities with the luxury
good, the coordinates and the sailing time."""

import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot

from .models import PublicMarketOrder, PublicMarketPurchase
from .public_market import sail_label, sail_seconds


def _city(cid, name, x, *, bo=False, luxury=2):
    return {"id": cid, "name": name, "x": x, "y": 10, "tradegood": luxury,
            "buildings": [{"building": "branchOffice", "position": 4, "level": 10}] if bo else []}


@override_settings(AGENT_TOKEN="test-agent-token", AGENT_ALLOWED_IPS="")
class SellerRefundTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.node = Node.objects.create(name="agente")
        self.account = Account.objects.create(node=self.node, label="Conta", email="c@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, server_id="s78-br",
                                             server_language="br", server_number=78, name="Construtor",
                                             open_for_public_market=True)
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, military={},
                                       base_snapshot={"gold": 900000},
                                       cities=[_city(10, "Porto", 10, bo=True), _city(11, "Vila", 12)])

    def _post(self, path, data):
        return self.client.post(f"/api/agent/market/{path}", data=json.dumps(data), content_type="application/json",
                                HTTP_X_AGENT_TOKEN="test-agent-token", HTTP_X_AGENT_NODE_ID=str(self.node.pk))

    def _order(self, resource_idx=2):
        return self._post("public-orders/create/", {"game_account_id": str(self.ga.pk), "target_city_id": 11,
                                                    "resource_idx": resource_idx, "amount_needed": 5000,
                                                    "amount_target": 5000}).json()["order_id"]

    def _buy(self, order_id, seller=44756, amount=5000, arrival=18000):
        return self._post(f"public-orders/{order_id}/purchase/", {
            "seller_city_id": seller, "seller_city_name": "Longe", "seller_player": "Soul Split", "amount": amount,
            "unit_price": 10, "ships": 10, "gold_before": 900000, "gold_after": 850000,
            "arrival_seconds": arrival}).json()["purchase_id"]

    def _limits(self, offers, resource_idx=2):
        return self._post("public-offers/allowed/", {"game_account_id": str(self.ga.pk), "offers": offers,
                                                     "resource_idx": resource_idx}).json()

    def test_a_refunded_trip_comes_off_what_was_bought_and_the_gold_spent(self):
        order_id = self._order()
        trip = self._buy(order_id)
        self.assertEqual(PublicMarketOrder.objects.get().amount_bought, 5000)
        self._post(f"public-orders/{order_id}/purchases/{trip}/", {"status": "refunded"})
        self._post(f"public-orders/{order_id}/purchases/{trip}/", {"status": "refunded"})     # twice: counted once
        order = PublicMarketOrder.objects.get()
        purchase = PublicMarketPurchase.objects.get()
        self.assertEqual((order.amount_bought, order.gold_spent, order.status), (0, 0, "open"))
        self.assertEqual((purchase.status, purchase.get_status_display()), ("refunded", "Devolvida pelo vendedor"))
        self.assertTrue(purchase.note)

    def test_the_seller_that_did_not_deliver_stays_out_for_that_resource(self):
        order_id = self._order()
        self._post(f"public-orders/{order_id}/purchases/{self._buy(order_id)}/", {"status": "refunded"})
        offers = [{"city_id": 44756, "player_name": "Soul Split"}, {"city_id": 91, "player_name": "Outro"}]
        self.assertEqual(self._limits(offers)["allowed_city_ids"], [91])
        self.assertEqual(self._limits(offers, resource_idx=0)["allowed_city_ids"], [44756, 91])     # other resource
        # without the resource (the surplus sale asks this way) nothing changes
        plain = self._post("public-offers/allowed/", {"game_account_id": str(self.ga.pk), "offers": offers}).json()
        self.assertEqual(plain, {"allowed_city_ids": [44756, 91]})
        PublicMarketPurchase.objects.update(updated_at=timezone.now() - timedelta(hours=7))
        self.assertEqual(self._limits(offers)["allowed_city_ids"], [44756, 91])                   # back after hours

    def test_what_is_ours_and_not_loaded_yet_is_taken(self):
        order_id = self._order()
        self._buy(order_id, seller=91, amount=3000, arrival=18000)
        self.assertEqual(self._limits([{"city_id": 91, "player_name": "Outro"}])["taken"], {"91": 3000})
        # past halfway the ships loaded: the listing the game shows already dropped
        PublicMarketPurchase.objects.update(bought_at=timezone.now() - timedelta(hours=3),
                                            arrival_at=timezone.now() + timedelta(hours=2))
        self.assertEqual(self._limits([{"city_id": 91, "player_name": "Outro"}])["taken"], {})

    def test_the_timeline_and_the_balance(self):
        order_id = self._order()
        self._post(f"public-orders/{order_id}/purchases/{self._buy(order_id)}/", {"status": "refunded"})
        from .home import order_story, public_balance

        story = order_story(f"geral:{PublicMarketOrder.objects.get().pk}")
        self.assertIn("Devolvida pelo vendedor", [step["title"] for step in story["steps"]])
        self.assertEqual(public_balance(days=0)["totals"]["gold"], 0)


@override_settings(AGENT_TOKEN="test-agent-token", AGENT_ALLOWED_IPS="")
class TradePickerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        node = self.node = Node.objects.create(name="agente")
        self.gas = []
        for n, (name, cities) in enumerate([("Beta", [_city(10, "Porto", 33, bo=True, luxury=1), _city(12, "Ilha", 40, bo=True, luxury=3)]),
                                            ("Alfa", [_city(20, "Vila", 50, bo=True, luxury=4)])], start=1):
            account = Account.objects.create(node=node, label=name, email=f"{n}@example.com", password_enc="x")
            ga = GameAccount.objects.create(account=account, lobby_account_id=n, server_id="s78-br", server_language="br",
                                            server_number=78, name=name)
            AccountSnapshot.objects.create(account=account, game_account=ga, military={}, base_snapshot={}, cities=cities)
            self.gas.append(ga)

    def _scan(self, ga, city_id, name, distance):
        return self.client.post("/api/agent/market/public-scan/", data=json.dumps({
            "game_account_id": str(ga.pk), "scans": [{"city_id": city_id, "city_name": name, "kind": "full", "bo_level": 10,
                                                       "max_range": 9, "range_before": 9, "offers": [{
                "city_id": 900, "city_name": "Longe", "player_name": "Outro", "goods_per_minute": 100, "amount": 5000,
                "unit_price": 9, "distance": distance, "offer_type": 444, "resource_idx": 2}]}]}),
            content_type="application/json", HTTP_X_AGENT_TOKEN="test-agent-token", HTTP_X_AGENT_NODE_ID=str(self.node.pk))

    def test_sailing_time(self):
        self.assertEqual((sail_seconds(0), sail_seconds(1), sail_seconds(12)), (600, 1200, 14400))
        self.assertLess(sail_seconds(12, 20), sail_seconds(12))
        self.assertEqual((sail_label(300), sail_label(600), sail_label(7200), sail_label(5400)), ("5min", "10min", "2h00", "1h30"))

    def test_cities_grouped_by_account_with_luxury_coordinates_and_hours(self):
        self._scan(self.gas[0], 10, "Porto", 12)
        self._scan(self.gas[0], 12, "Ilha", 3)
        self._scan(self.gas[1], 20, "Vila", 1)
        from .public_market import public_market_overview

        row = public_market_overview(resource_idx=2)["offers"][0]
        groups = [(g["account"], [(t["city"], t["coords"], t["luxury"], t["sail"]) for t in g["options"]])
                  for g in row.trade_groups]
        self.assertEqual(groups, [("Alfa", [("Vila", "50:10", 4, "20min")]),
                                  ("Beta", [("Ilha", "40:10", 3, "1h00"), ("Porto", "33:10", 1, "4h00")])])
        self.assertEqual(row.trade_default["city"], "Vila")       # the nearest is the default
        html = self.client.get(reverse("market:public-market"), {"resource": 2}).content.decode()
        self.assertIn('class="mk-tp-list"', html)
        self.assertIn("[40:10]", html)
        self.assertIn('<span class="mk-sub">', html)               # "Visto" inside the cell, not on it
        self.assertNotIn('<td class="mk-sub"', html)
