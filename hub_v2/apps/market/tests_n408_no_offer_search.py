"""N-408: a construction plan with nobody selling what it lacks keeps one order looking (1 h, then every 2 h), sooner
when another reading shows a seller within reach, and the screens show one card instead of one per try."""

from datetime import timedelta

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.worldintel.models import WorldDump, WorldDumpCity, WorldDumpIsland

from . import tests_n350_public_market_buy as base
from .home import history, order_story
from .models import PublicMarketOffer, PublicMarketOrder, PublicMarketScan
from .public_buy import orders_for_plan


@override_settings(AGENT_TOKEN="test-agent-token", AGENT_ALLOWED_IPS="")
class NoOfferSearchTests(base.PublicMarketOrderTests):
    def setUp(self):
        super().setUp()
        self.plan = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1002,
                                       inputs_json="{}", status="scheduled")

    def _ask(self, **extra):
        return self._order(source_job_id=str(self.plan.pk), **extra)

    def _empty(self, reason="sem oferta de madeira ao alcance", ago=timedelta(0)):
        order = PublicMarketOrder.objects.get(status="open")
        self._post(f"public-orders/{order.pk}/finish/", {"status": "stopped", "reason": reason})
        PublicMarketOrder.objects.filter(pk=order.pk).update(finished_at=timezone.now() - ago)
        return PublicMarketOrder.objects.get(pk=order.pk)

    def _seen(self, city_id=91, x=14, price=8, server="s78-br", minutes=0, player="Estranho"):
        """A seller at [x:10] read by the other account now."""
        other = GameAccount.objects.get(name="Vizinho")
        GameAccount.objects.filter(pk=other.pk).update(server_id=server)
        dump = WorldDump.objects.create(account=other.account, game_account=other, captured_at=timezone.now())
        island = WorldDumpIsland.objects.create(dump=dump, island_id=str(city_id), x=x, y=10)
        WorldDumpCity.objects.create(dump=dump, island=island, game_city_id=str(city_id))
        scan = PublicMarketScan.objects.create(game_account=other, city_id=77, kind="full",
                                               scanned_at=timezone.now() + timedelta(minutes=minutes))
        PublicMarketOffer.objects.create(scan=scan, kind="sell", resource_idx=0, city_id=city_id, player_name=player,
                                         amount=9000, unit_price=price, distance=2)

    def test_the_same_order_looks_again_and_then_waits_two_hours(self):
        first = self._ask(purpose="Muro Lv 3")["order_id"]
        self._empty(ago=timedelta(minutes=50))
        self.assertEqual(self._ask()["error"], "cooldown")
        self._empty_at(first, timedelta(minutes=61))
        again = self._ask(amount_needed=4000, amount_target=9000, purpose="Muro Lv 4")
        self.assertTrue(again["ok"] and again["created"])
        self.assertEqual(again["order_id"], first)
        order = PublicMarketOrder.objects.get()
        self.assertEqual((order.status, order.attempts, order.amount_target, order.finished_at), ("open", 2, 9000, None))
        self.assertEqual(order.purpose, "Muro Lv 4 em Vila")
        self.assertEqual(Job.objects.filter(action_code=812).count(), 2)
        self._empty(ago=timedelta(minutes=110))
        self.assertEqual(self._ask()["error"], "cooldown")
        self._empty_at(first, timedelta(minutes=121))
        self.assertTrue(self._ask()["ok"])
        self.assertEqual(PublicMarketOrder.objects.get().attempts, 3)

    def _empty_at(self, pk, ago):
        PublicMarketOrder.objects.filter(pk=pk).update(finished_at=timezone.now() - ago)

    def test_another_plan_and_other_reasons_make_a_new_order_after_one_hour(self):
        self._ask()
        self._empty(reason="ouro na reserva", ago=timedelta(minutes=61))
        self.assertTrue(self._ask()["ok"])
        self.assertEqual(PublicMarketOrder.objects.count(), 2)
        self._empty(ago=timedelta(minutes=61))
        self.plan = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1002,
                                       inputs_json="{}", status="scheduled")
        self.assertTrue(self._ask()["ok"])
        self.assertEqual(PublicMarketOrder.objects.count(), 3)

    def test_a_purchase_starts_the_count_over(self):
        order_id = self._ask()["order_id"]
        self._post(f"public-orders/{order_id}/purchase/", {"seller_city_id": 91, "amount": 1000, "unit_price": 8})
        self._empty(ago=timedelta(minutes=61))
        self.assertNotEqual(self._ask()["order_id"], order_id)
        self.assertEqual(PublicMarketOrder.objects.get(status="open").attempts, 1)

    def test_a_seller_another_account_saw_brings_the_try_forward_once(self):
        self._ask()
        self._empty(ago=timedelta(minutes=5))
        self._seen()
        self.assertTrue(self._ask()["ok"])
        order = self._empty(ago=timedelta(minutes=5))
        self.assertEqual((order.attempts, order.woken_by), (2, [91]))
        self.assertEqual(self._ask()["error"], "cooldown")      # the same seller does not do it again

    def test_sellers_that_cannot_serve_do_not_bring_it_forward(self):
        for extra in ({"x": 16}, {"minutes": -30}, {"server": "s79-br"}, {"player": "Vizinho"}):
            with self.subTest(extra):
                PublicMarketOrder.objects.all().delete()
                PublicMarketScan.objects.all().delete()
                WorldDump.objects.all().delete()
                self._ask()
                self._empty(ago=timedelta(minutes=5))
                self._seen(**extra)
                self.assertEqual(self._ask()["error"], "cooldown")
        PublicMarketScan.objects.all().delete()
        self._seen(price=30, city_id=92)
        GameAccount.objects.filter(pk=self.ga.pk).update(public_market_max_price=20)
        self.assertEqual(self._ask()["error"], "cooldown")

    def _old_tries(self, amount=40):
        for n in range(amount):
            order = PublicMarketOrder.objects.create(
                game_account=self.ga, source_job=self.plan, resource_idx=3, target_city_id=11, target_city_name="Vila",
                buyer_city_id=10, buyer_city_name="Porto", amount_target=5000, status="stopped",
                reason="sem oferta de cristal ao alcance", finished_at=timezone.now() - timedelta(hours=n))
            PublicMarketOrder.objects.filter(pk=order.pk).update(created_at=order.finished_at)

    def test_the_plan_shows_one_card_and_never_hides_a_purchase(self):
        bought = self._ask()["order_id"]
        self._post(f"public-orders/{bought}/purchase/", {"seller_city_id": 91, "seller_player": "Estranho",
                                                         "amount": 1000, "unit_price": 8})
        PublicMarketOrder.objects.filter(pk=bought).update(created_at=timezone.now() - timedelta(days=9))
        self._old_tries()
        shown = orders_for_plan(self.plan)
        self.assertEqual([str(o.pk) for o in shown["orders"]], [bought])
        self.assertEqual([(s["tries"], s["looking"], s["for_cities"]) for s in shown["searches"]], [(40, True, ["Vila"])])
        html = self.client.get(reverse("jobs:job-detail", args=[self.plan.pk])).content.decode()
        self.assertEqual(html.count("Procurando oferta"), 1)
        self.assertIn("Estranho", html)

    def test_the_history_has_one_line_and_its_story(self):
        self._old_tries()
        entries = list(history({})["page"])
        self.assertEqual([(e["state"], e["state_label"], e["reason"]) for e in entries],
                         [("stopped", "procurando oferta", "40 tentativas")])
        story = order_story(entries[0]["key"])
        self.assertEqual([s["title"] for s in story["steps"]],
                         ["Pedido pelo plano", "Sem oferta ao alcance · 40 tentativas", "Procura de novo"])
        PublicMarketOrder.objects.update(finished_at=timezone.now() - timedelta(days=2))
        self.assertEqual(list(history({})["page"])[0]["state_label"], "sem oferta")
        self.assertEqual(self.client.get(reverse("market:dashboard") + "?tab=historico").status_code, 200)

    def test_a_purchase_reading_updates_the_range_of_a_grown_market(self):
        scan = PublicMarketScan.objects.create(game_account=self.ga, city_id=10, kind="full", bo_level=4, max_range=2,
                                               range_before=2, scanned_at=timezone.now())
        self._post("public-scan/", {"game_account_id": str(self.ga.pk), "scans": [
            {"city_id": 10, "city_name": "Porto", "kind": "full", "bo_level": 0, "max_range": 5, "offers": [],
             "resources": [0]}]})
        scan.refresh_from_db()
        self.assertEqual((scan.bo_level, scan.max_range, scan.range_before), (10, 5, 5))
