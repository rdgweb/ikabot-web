"""N-239, N-231 and N-260: contracting inside the system, giving up in the first 7 days, receipts and who runs the platform."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts import platform_reserve
from apps.accounts.models import Account, AgentProvisionRequest
from apps.accounts.platform_agent import finish_request
from apps.notifications import admin
from apps.notifications.models import Notification
from apps.orgs.models import Membership, Organization
from apps.orgs.tests_system import Base

from .asaas import AsaasError
from .models import BillingAccount, BillingEvent
from .services import handle_event, set_agent_addon, set_billing_open, set_proxy_addon, state_of


@override_settings(ASAAS_API_KEY="k", ASAAS_SANDBOX=True)
class Case(Base):
    def setUp(self):
        super().setUp()
        set_billing_open(True)
        self.chief = get_user_model().objects.create_superuser(username="chefe", password="x", email="")
        self.count = 0
        self.asaas = {}
        for name in ("update_subscription_value", "cancel_subscription", "refund", "create_payment_link"):
            started = patch(f"apps.billing.asaas.{name}")
            self.asaas[name] = started.start()
            self.addCleanup(started.stop)
        self.asaas["refund"].return_value = ""
        self.asaas["create_payment_link"].return_value = ("lnk", "https://sandbox.asaas.com/c/lnk")
        self.client.force_login(self.tester)
        self.url = reverse("billing:plan")

    @property
    def plan(self):
        return BillingAccount.objects.get(organization=self.org)

    def tell(self, event, payment="pay_1", subscription="sub_1", **extra):
        self.count += 1
        obj = {"object": "payment", "id": payment, "customer": "cus_1", "value": 29.9, "billingType": "CREDIT_CARD",
               "dueDate": timezone.localdate().isoformat(), "paymentLink": "lnk", "subscription": subscription, **extra}
        return handle_event({"id": f"e{self.count}", "event": event, "payment": obj})

    def contract(self, limit="10", **choice):
        return self.client.post(self.url, {"limit": limit, **choice})

    def told(self, kind):
        return list(Notification.objects.filter(user=self.chief, kind=kind).order_by("created_at").values_list("title", flat=True))


class ChoiceTests(Case):
    def test_what_was_chosen_is_charged_and_happens_only_when_paid(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Conta T")
        self.assertContains(page, 'x-effect="$el.value = big"')      # the size above the table is sent as shown
        self.contract(**{f"run_{self.account.pk}": "platform"})                 # no proxies of its own: they come along
        self.assertEqual(self.asaas["create_payment_link"].call_args.kwargs["value"], Decimal("49.70"))
        self.account.refresh_from_db()
        self.assertFalse(self.account.platform_agent)
        self.assertEqual(self.tell("PAYMENT_CONFIRMED"), "paid")
        self.account.refresh_from_db()
        self.assertTrue(self.account.platform_agent and self.account.platform_proxies and self.account.platform_agent_billed)
        self.assertEqual(self.plan.link_choice, {})
        self.tell("PAYMENT_RECEIVED")                                           # the card settling later repeats nothing
        self.assertEqual(AgentProvisionRequest._base_manager.filter(action="create").count(), 1)
        page = self.client.get(self.url)
        self.assertContains(page, "Até 10 subcontas, com 1 agente(s) da plataforma e proxies para 1 conta(s)")
        self.assertContains(page, "R$ 49,70/mês")

    def test_an_account_brought_home_leaves_the_platform_when_paid(self):
        self.assertTrue(set_proxy_addon(self.billing, self.account, True)["ok"])
        self.assertTrue(set_agent_addon(self.billing, self.account, True)["ok"])
        self.contract(**{f"run_{self.account.pk}": "own"})
        self.assertEqual(self.asaas["create_payment_link"].call_args.kwargs["value"], Decimal("29.90"))
        self.account.refresh_from_db()
        self.assertTrue(self.account.platform_agent)                            # the trial goes on until the payment
        self.tell("PAYMENT_CONFIRMED")
        self.account.refresh_from_db()
        self.assertEqual((self.account.platform_agent, self.account.platform_proxies, self.account.node), (False, False, self.node))

    def test_no_room_is_said_before_paying(self):
        with self.settings(PLATFORM_AGENT_LIMIT=0):
            self.contract(**{f"run_{self.account.pk}": "platform"})
        self.asaas["create_payment_link"].assert_not_called()

    def test_another_organizations_account_is_ignored(self):
        other = Organization.objects.create(name="Outra", slug="outra")
        theirs = Account._base_manager.create(node=self.node, label="Alheia", email="a@example.com", password_enc="x", organization=other)
        self.contract(**{f"run_{theirs.pk}": "platform", f"proxies_{theirs.pk}": "on"})
        self.assertNotIn(str(theirs.pk), self.plan.link_choice)
        self.assertEqual(self.asaas["create_payment_link"].call_args.kwargs["value"], Decimal("29.90"))


class WithdrawTests(Case):
    def subscribe(self, **extra):
        self.contract()
        self.tell("PAYMENT_CONFIRMED", **extra)

    def test_in_the_first_7_days_everything_goes_back_once(self):
        self.subscribe()
        self.assertContains(self.client.get(self.url), "Desistir e receber de volta")
        self.client.post(self.url, {"action": "withdraw"})
        self.client.post(self.url, {"action": "withdraw"})
        self.asaas["refund"].assert_called_once_with("pay_1", "CREDIT_CARD", "Desistência em até 7 dias")
        self.asaas["cancel_subscription"].assert_called_once_with("sub_1")
        self.assertFalse(state_of(self.plan).allows_work)
        self.assertContains(self.client.get(self.url), "a caminho de quem pagou")
        self.tell("PAYMENT_REFUNDED")
        self.assertContains(self.client.get(self.url), "Devolução concluída")
        self.assertEqual(self.told("admin_payment"), ["Pagamento recebido: Teste", "Desistência: Teste", "Devolução concluída: Teste"])

    def test_after_7_days_or_on_a_second_contract_there_is_none(self):
        self.subscribe()
        BillingEvent.objects.update(received_at=timezone.now() - timedelta(days=7, minutes=1))
        self.assertNotContains(self.client.get(self.url), "Desistir e receber de volta")
        self.client.post(self.url, {"action": "withdraw"})
        self.asaas["refund"].assert_not_called()
        self.assertEqual(self.plan.status, BillingAccount.ACTIVE)

    def test_only_who_pays_may_give_up_or_see_a_receipt(self):
        self.subscribe()
        operator = get_user_model()(username="op")
        operator._own_organization = True
        operator.save()
        Membership.objects.create(organization=self.org, user=operator, role=Membership.OPERATOR)
        self.client.force_login(operator)
        self.assertEqual(self.client.post(self.url, {"action": "withdraw"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("billing:receipt", args=["pay_1"])).status_code, 404)

    def test_a_boleto_asks_for_the_bank_account(self):
        self.asaas["refund"].return_value = "https://www.asaas.com/r/1"
        self.subscribe(billingType="BOLETO")
        self.client.post(self.url, {"action": "withdraw"})
        self.assertContains(self.client.get(self.url), "https://www.asaas.com/r/1")

    def test_a_refund_the_asaas_refuses_is_left_to_the_administrator(self):
        self.subscribe()
        self.asaas["refund"].side_effect = AsaasError("Saldo insuficiente")
        self.client.post(self.url, {"action": "withdraw"})
        self.assertIn("Devolução pendente: Teste", self.told("admin_payment"))
        self.asaas["refund"].side_effect = None
        self.client.force_login(self.chief)
        self.client.post(reverse("system-organization", args=[self.org.pk]), {"action": "refund", "payment": "pay_1"})
        self.assertEqual(self.asaas["refund"].call_args.args[0], "pay_1")

    def test_if_the_subscription_does_not_end_nothing_is_given_back(self):
        self.subscribe()
        self.asaas["cancel_subscription"].side_effect = AsaasError("fora do ar")
        self.client.post(self.url, {"action": "withdraw"})
        self.asaas["refund"].assert_not_called()
        self.assertIsNone(self.plan.refund_asked_at)

    def test_the_receipt_says_what_was_paid_and_belongs_to_the_organization(self):
        self.subscribe()
        url = reverse("billing:receipt", args=["pay_1"])
        page = self.client.get(url)
        for text in ("R$ 29,90", "Até 10 subcontas", "Cartão", "não é nota fiscal"):
            self.assertContains(page, text)
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertEqual(self.client.get(reverse("billing:receipt", args=["pay_x"])).status_code, 404)
        stranger = get_user_model()(username="alheio")
        stranger._own_organization = True
        stranger.save()
        Membership.objects.create(organization=Organization.objects.create(name="Outra", slug="outra"), user=stranger, role="owner")
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(url).status_code, 404)


class AdministrationTests(Case):
    def test_agents_payments_and_customers_reach_only_the_administrator(self):
        Organization.objects.create(name="Chegou", slug="chegou")
        set_proxy_addon(self.billing, self.account, True)
        set_agent_addon(self.billing, self.account, True)
        job = AgentProvisionRequest._base_manager.get(action="create")
        AgentProvisionRequest._base_manager.filter(pk=job.pk).update(status="running")
        self.assertTrue(finish_request(self.host, job.pk, "succeeded", ""))
        self.tell("PAYMENT_OVERDUE", customer="ninguem", subscription="sub_9", paymentLink="x")
        self.assertEqual(self.told("admin_customer"), ["Nova organização: Chegou"])
        self.assertEqual(self.told("admin_agent"), ["Agente criado: Teste"])
        self.assertEqual(self.told("admin_payment"), ["Pagamento vencido: sem organização"])
        self.assertFalse(Notification.objects.filter(user=self.tester, category="administracao").exists())

    def test_no_room_a_machine_away_and_a_trial_over(self):
        with self.settings(PLATFORM_AGENT_LIMIT=0), self.assertRaises(ValueError):
            platform_reserve.reserve(self.org)
        self.assertEqual(self.told("admin_machine"), ["Sem vaga para Teste"])
        type(self.host)._base_manager.filter(pk=self.host.pk).update(last_seen_at=timezone.now() - timedelta(hours=1))
        BillingAccount.objects.filter(pk=self.billing.pk).update(trial_ends_at=timezone.now() - timedelta(minutes=1))
        admin.check()
        admin.check()
        self.assertEqual(self.told("admin_machine")[1:], ["Máquina fora do ar: docker-plataforma"])
        self.assertEqual(self.told("admin_customer"), ["Teste encerrado: Teste"])

    def test_the_switches_are_only_the_administrators(self):
        url = reverse("notifications:preferences")
        self.assertNotContains(self.client.get(url), "Agentes da plataforma")
        self.client.force_login(self.chief)
        self.assertContains(self.client.get(url), "Agentes da plataforma")
        for tab in ("maquinas", "cobranca"):
            self.assertContains(self.client.get(reverse("system-organizations") + f"?aba={tab}"), f"tab: '{tab}'")
