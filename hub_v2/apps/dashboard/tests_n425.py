"""N-425: a new user is told the next step, the first reading is asked by itself, and the trial's end is told once."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.billing import service_mail
from apps.billing.services import account_for, set_billing_open
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job, JobLog
from apps.orgs.services import own_organization
from apps.users.models import ServiceMail


class NewUserTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model()(username="ana", email="ana@example.com")
        self.user._own_organization = True
        self.user.set_password("x")
        self.user.save()
        self.org = own_organization(self.user, "Porto")
        self.client.force_login(self.user)

    def account(self, online=True):
        self.node = Node._base_manager.create(name="pc", organization=self.org, transport="https",
                                              agent_last_seen_at=timezone.now() if online else None)
        return Account._base_manager.create(node=self.node, label="Principal", email="jogo@example.com", password_enc="x", organization=self.org)

    def discover(self, account, worlds):
        job = Job._base_manager.create(account=account, node=account.node, action_code=101, status="running", started_at=timezone.now())
        rows = [{"lobby_account_id": 900 + n, "server_id": f"s{n}-br", "server_number": n, "server_language": "br", "name": f"Ana{n}"} for n in worlds]
        JobLog._base_manager.create(job=job, level="info", message="DISCOVER_RESULT:" + json.dumps(rows))
        job.status = "finished"
        job.finished_at = timezone.now()
        job.save()
        return job

    def home(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        return page.context["start"], page.content.decode()

    def readings(self):
        return Job._base_manager.filter(action_code=100)

    def test_each_step(self):
        start, page = self.home()
        self.assertEqual((start["title"], start["href"]), ("Cadastre sua primeira conta do jogo", reverse("accounts:account-create")))
        self.assertNotIn("Tudo em ordem", page)
        self.assertNotIn('id="dash-empire"', page)
        account = self.account(online=False)
        start, page = self.home()
        self.assertEqual((start["title"], start["href"]), ("Instale o agente no seu computador", reverse("accounts:node-deploy", args=[self.node.pk])))
        Node._base_manager.filter(pk=self.node.pk).update(agent_last_seen_at=timezone.now())
        self.discover(account, (1, 2))
        start, page = self.home()
        self.assertEqual(start["title"], "Lendo suas cidades")
        self.assertNotIn("sem leitura", page)                       # it is on the way, nothing is failing
        self.readings().update(status="error")
        start, page = self.home()
        self.assertTrue(start["read_all"])
        self.assertIn(reverse("game:check-status-all"), page)
        ga = GameAccount._base_manager.first()
        AccountSnapshot._base_manager.create(account=account, game_account=ga, cities=[])
        start, page = self.home()
        self.assertIsNone(start)
        self.assertIn('id="dash-empire"', page)

    def test_the_worlds_that_arrive_are_read_one_after_another(self):
        account = self.account()
        self.discover(account, range(1, 7))                        # the trial keeps 4 on
        rows = list(self.readings().order_by("created_at"))
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row.game_account.active for row in rows))
        times = [row.scheduled_for for row in rows]
        self.assertIsNone(times[0])
        self.assertTrue(all(b - a >= timedelta(seconds=19) for a, b in zip(times[1:], times[2:])))
        self.discover(account, range(1, 7))                        # again: nothing is asked twice
        self.assertEqual(self.readings().count(), 4)

    def test_worlds_already_here_are_left_alone(self):
        account = self.account()
        old = GameAccount._base_manager.create(account=account, lobby_account_id=901, server_id="s1-br", server_number=1, server_language="br", name="Ana1")
        GameAccount._base_manager.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=30))
        self.discover(account, (1, 2))
        self.assertEqual([row.game_account.server_id for row in self.readings()], ["s2-br"])

    def test_a_world_switched_on_is_read_only_the_first_time(self):
        account = self.account()
        self.discover(account, range(1, 6))
        paused = GameAccount._base_manager.get(active=False)
        GameAccount._base_manager.filter(active=True).first().delete()
        for _ in range(3):                                         # on, off, on
            self.client.post(reverse("orgs:subaccounts"), {"world": str(paused.pk)})
        paused.refresh_from_db()
        self.assertTrue(paused.active)
        self.assertEqual(self.readings().filter(game_account=paused).count(), 1)

    def test_the_guide_shows_prices_only_with_the_plans_open(self):
        url = reverse("settings_app:tour-state")
        state = self.client.get(url).json()
        self.assertEqual((state["customer"], state["platform_free"], state["prices"]), (True, True, False))
        set_billing_open(True)
        self.assertTrue(self.client.get(url).json()["prices"])

    def test_the_end_of_the_trial_is_told_once(self):
        plan = account_for(self.org)
        type(plan).objects.filter(pk=plan.pk).update(created_at=timezone.now() - timedelta(days=7), trial_ends_at=timezone.now() + timedelta(hours=20))
        for _ in range(2):
            service_mail.trial_notices()
        before = ServiceMail.objects.get()
        self.assertIn("Seu teste termina em", before.subject)
        self.assertIn("/suporte/", before.body)                    # the plans are closed: that page would not open
        self.assertNotIn("/organizacao/plano/", before.body)
        type(plan).objects.filter(pk=plan.pk).update(trial_ends_at=timezone.now() - timedelta(minutes=5))
        set_billing_open(True)
        for _ in range(2):
            service_mail.trial_notices()
        after = ServiceMail.objects.get(subject="Seu teste terminou")
        self.assertIn("/organizacao/plano/", after.body)
        self.assertEqual(ServiceMail.objects.count(), 2)

    def test_who_had_no_trial_gets_no_farewell(self):
        plan = account_for(self.org)
        type(plan).objects.filter(pk=plan.pk).update(trial_ends_at=timezone.now())
        service_mail.trial_notices()
        self.assertFalse(ServiceMail.objects.exists())
