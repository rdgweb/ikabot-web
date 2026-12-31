"""N-457: Trocar Favor — the leftover favor buys the prizes the user chose, in the user's order."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.jobs.services.favor_rewards import form_context, parse_order, shrine_need

CITIES = [{"id": "11", "name": "Alpha", "buildings": [], "tradegood": 1, "shrine_state": {"gods": {
    "1": {"progress": 0, "grace_seconds": 0}, "2": {"progress": 1000, "grace_seconds": 9}, "5": {"progress": 300, "grace_seconds": 9}}}}]


class TradeFavorTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(username="favor-form", email="favor@example.com", password="secret123")
        node = Node.objects.create(name="node-favor")
        account = Account.objects.create(node=node, label="Conta Favor", email="f@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=account, lobby_account_id=1, server_id="s1-br", server_language="br",
                                             server_number=1, name="Favor")
        self.snapshot = AccountSnapshot.objects.create(account=account, game_account=self.ga, military={}, cities=CITIES, base_snapshot={
            "current_favor": 1100, "favor_rewards": {"prizes": [
                {"key": "gold", "cost": 250, "amount": 50000}, {"key": "wine", "cost": 150, "amount": 400, "ready_at": (timezone.now() + timedelta(days=7)).isoformat()},
                {"key": "boost_wine", "cost": 700}, {"key": "boost_marble", "cost": 700},
                {"key": "unit_fundeiro", "name": "Fundeiro", "cost": 120, "amount": 8}]}})
        self.client.force_login(self.user)

    def submit(self, **data):
        with patch("apps.jobs.services.dispatch.dispatch_job"):
            return self.client.post(reverse("jobs:job-submit"), {"game_account": str(self.ga.pk), "action_code": "39",
                                                                 "favor_reserve": "", "favor_ceiling": "2200", **data})

    def test_the_form_draws_every_field_once(self):
        with patch("apps.jobs.views.create._get_cities", return_value=CITIES):
            html = self.client.get(reverse("jobs:job-form"), {"ga": str(self.ga.pk), "action": "39"}).content.decode()
        for name in ("prefer", "lacking_first", "favor_reserve", "favor_ceiling"):
            self.assertEqual(html.count(f'name="{name}"'), 1, name)

    def test_the_context_uses_what_the_account_read(self):
        ui = form_context(self.snapshot, CITIES, "gold,bless_pan")
        prizes = {p["key"]: p for p in ui["prizes"]}
        self.assertEqual((ui["favor"], ui["grace"], ui["need"], ui["order"]), (1100, 200, 900, ["gold", "bless_pan"]))
        self.assertEqual((prizes["gold"]["amount"], prizes["gold"]["wait"], prizes["wine"]["amount"]), (50000, 0, 400))
        self.assertGreater(prizes["wine"]["wait"], 6 * 86400)
        self.assertNotIn("bless_pan", prizes)                                   # the account's list does not have it
        self.assertEqual((prizes["boost_wine"]["no_city"], prizes["boost_marble"]["no_city"]), (False, True))
        self.assertEqual((prizes["unit_fundeiro"]["group"], prizes["unit_fundeiro"]["amount"]), ("units", 8))
        self.assertEqual(shrine_need([{"id": 1}]), (0, 0))
        self.assertFalse(ui["shrine_unread"])
        self.snapshot.cities = [{"id": "11", "buildings": [{"building": "shrineOfOlympus", "position": 9}]}]
        self.assertTrue(form_context(self.snapshot, [], "")["shrine_unread"])

    def test_before_the_first_reading_the_usual_list_comes_without_amounts(self):
        self.snapshot.base_snapshot = {"current_favor": 10}
        ui = form_context(self.snapshot, CITIES, "")
        self.assertFalse(ui["read"])
        self.assertEqual((len(ui["prizes"]), sum(p["amount"] for p in ui["prizes"])), (20, 0))

    def test_the_order_is_kept_and_unknown_names_leave(self):
        self.assertEqual(parse_order("gold, wine,gold,xx,unit_fundeiro"), ["gold", "wine", "unit_fundeiro"])
        self.submit(prefer="gold,xx,bless_pan,gold", lacking_first="on")
        inputs = json.loads(Job.objects.get(game_account=self.ga, action_code=39).inputs_json)
        self.assertEqual((inputs["prefer"], inputs["lacking_first"], int(inputs["favor_ceiling"])), ("gold,bless_pan", True, 2200))
        self.assertIn(inputs.get("favor_reserve"), (None, ""))

    def test_without_a_known_prize_nothing_is_created(self):
        for prefer in ("", "xx"):
            self.submit(prefer=prefer)
        self.assertFalse(Job.objects.filter(game_account=self.ga, action_code=39).exists())

    def test_one_loop_per_account(self):
        self.submit(prefer="gold")
        self.submit(prefer="wine")                      # the hub shows the one that exists and asks
        self.assertEqual(Job.objects.filter(game_account=self.ga, action_code=39).count(), 1)
        self.submit(prefer="wine", dup_decision="replace")
        waiting = Job.objects.filter(game_account=self.ga, action_code=39, status__in=("queued", "scheduled", "created"))
        self.assertEqual([json.loads(j.inputs_json)["prefer"] for j in waiting], ["wine"])

    def test_what_is_lacking_by_city(self):
        from apps.jobs.models import ConstructionResourceReservation
        from apps.jobs.services.favor_rewards import lacking

        job = Job.objects.create(account=self.ga.account, game_account=self.ga, node=self.ga.account.node, action_code=1002, status="queued")
        for city, good, short in (("11", "glas", 5000), ("12", "marble", 900), ("12", "wood", 0)):
            ConstructionResourceReservation.objects.create(job=job, account=self.ga.account, game_account=self.ga, city_id=city,
                                                           resource=good, shortfall_amount=short)
        self.snapshot.cities = [
            {"id": "11", "tradegood": 3, "current_resources": {"1": 100}, "wine_consumption": 50, "incoming_resources": {"crystal": 2000}},
            {"id": "12", "tradegood": 1, "current_resources": {"1": 0}, "wine_consumption": 50, "tradegood_production_per_hour": 60,
             "incoming_resources": {"marble": 1000}}]
        self.snapshot.save()
        self.assertEqual(lacking(self.ga.pk), {"11": {"crystal": 3000, "wine": 3500}})    # 12: covered on the way, and makes its wine
