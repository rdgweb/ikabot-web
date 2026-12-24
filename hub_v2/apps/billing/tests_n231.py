"""N-231: one payment counts once, whatever the order and the number of notices; the first charge is the total shown."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, Node

from .ledger import charges, compare
from .models import BillingAccount
from .services import account_for, handle_event, set_billing_open, state_of
from .tests import customer


@override_settings(ASAAS_API_KEY="k", ASAAS_SANDBOX=True)
class NoticesTests(TestCase):
    def setUp(self):
        set_billing_open(True)
        self.user, self.org = customer()
        self.today = timezone.localdate()
        account = account_for(self.org)
        BillingAccount.objects.filter(pk=account.pk).update(link_id="lnk", link_url="https://x/lnk", link_limit=10)
        self.count = 0
        for target in ("apps.billing.services._notify", "apps.billing.asaas.update_subscription_value"):
            started = patch(target)
            setattr(self, target.rsplit(".", 1)[1].strip("_"), started.start())
            self.addCleanup(started.stop)

    @property
    def account(self):
        return BillingAccount.objects.get(organization=self.org)

    def tell(self, event, payment="pay_1", subscription="sub_1", due=0, **extra):
        self.count += 1
        obj = {"object": "payment", "id": payment, "customer": "cus_1", "value": 29.9, "dueDate": (self.today + timedelta(days=due)).isoformat()}
        if subscription:
            obj["subscription"] = subscription
        return handle_event({"id": f"evt_{self.count}", "event": event, "payment": {**obj, **extra}})

    def tell_subscription(self, event, subscription="sub_1", **extra):
        self.count += 1
        return handle_event({"id": f"evt_{self.count}", "event": event,
                             "subscription": {"object": "subscription", "id": subscription, "customer": "cus_1", **extra}})

    def pay(self, **extra):
        return self.tell("PAYMENT_CONFIRMED", paymentLink="lnk", **extra)

    def test_the_card_settling_a_month_later_changes_nothing(self):
        self.assertEqual(self.pay(), "paid")
        until = self.account.paid_until
        self.assertEqual((self.account.limit, self.account.link_limit, self.account.subscription_id), (10, None, "sub_1"))
        node = Node.objects.create(name="n", organization=self.org)
        lobby = Account.objects.create(node=node, label="L", email="l@example.com", password_enc="x", organization=self.org, platform_proxies=True)
        BillingAccount.objects.filter(organization=self.org).update(pending_limit=4)      # both chosen after the payment
        self.notify.reset_mock()
        self.assertEqual(self.tell("PAYMENT_RECEIVED"), "already-paid")
        lobby.refresh_from_db()
        self.assertEqual((self.account.paid_until, self.account.limit, self.account.pending_limit), (until, 10, 4))
        self.assertFalse(lobby.platform_proxies_billed)
        self.notify.assert_not_called()

    def test_settling_after_canceling_does_not_bring_the_plan_back(self):
        self.pay()
        self.tell_subscription("SUBSCRIPTION_DELETED")
        self.assertEqual(self.account.status, BillingAccount.CANCELED)
        self.tell("PAYMENT_RECEIVED")
        self.assertEqual(self.account.status, BillingAccount.CANCELED)
        self.assertEqual(self.tell("PAYMENT_CONFIRMED", payment="pay_2", due=5), "paid")      # a charge still open, paid after canceling
        self.assertEqual(self.account.status, BillingAccount.CANCELED)
        self.assertEqual(state_of(self.account).code, "active")                               # what was paid is honored

    def test_payment_before_the_subscription_and_the_warning_after_the_payment(self):
        self.assertEqual(self.pay(), "paid")
        self.assertEqual(self.tell_subscription("SUBSCRIPTION_CREATED", paymentLink="lnk"), "seen")
        self.assertEqual(self.account.limit, 10)
        self.assertEqual(self.tell("PAYMENT_OVERDUE"), "already-settled")
        self.assertEqual(self.notify.call_count, 1)                                           # only "confirmed"

    def test_a_refund_told_first_wins(self):
        self.pay()
        self.assertEqual(self.tell("PAYMENT_REFUNDED", payment="pay_2", due=30), "refunded")
        until = self.account.paid_until
        self.assertEqual(self.tell("PAYMENT_CONFIRMED", payment="pay_2", due=30), "already-undone")
        self.assertEqual(self.account.paid_until, until)

    def test_refunding_a_small_difference_keeps_the_paid_month(self):
        self.pay()
        BillingAccount.objects.filter(organization=self.org).update(upgrade_payment_id="up", upgrade_limit=20)
        self.assertEqual(self.tell("PAYMENT_CONFIRMED", payment="up", subscription=None, due=2), "upgraded")
        until = self.account.paid_until
        self.tell("PAYMENT_REFUNDED", payment="up", subscription=None, due=2)
        self.assertEqual(self.account.paid_until, until)

    def test_an_old_subscription_ending_or_renamed_leaves_the_new_one(self):
        self.pay()
        self.tell_subscription("SUBSCRIPTION_DELETED")
        BillingAccount.objects.filter(organization=self.org).update(link_id="lnk2", link_limit=20)
        self.tell_subscription("SUBSCRIPTION_CREATED", subscription="sub_2", paymentLink="lnk2")
        self.assertEqual((self.account.subscription_id, self.account.limit), ("sub_2", 10))   # its tier waits for its payment
        self.assertEqual(self.tell("PAYMENT_CONFIRMED", payment="pay_9", subscription="sub_2", due=1), "paid")
        self.assertEqual((self.account.status, self.account.limit), (BillingAccount.ACTIVE, 20))
        self.assertEqual(self.tell_subscription("SUBSCRIPTION_INACTIVATED"), "old-subscription")
        self.tell_subscription("SUBSCRIPTION_UPDATED")
        self.assertEqual((self.account.status, self.account.subscription_id), (BillingAccount.ACTIVE, "sub_2"))

    def test_the_history_shows_each_charge_once(self):
        self.pay()
        self.tell("PAYMENT_RECEIVED")
        self.tell("PAYMENT_OVERDUE", payment="pay_2", due=30)
        self.tell("PAYMENT_CONFIRMED", payment="up", subscription=None, value=8.5)
        rows = {row["id"]: (row["kind"], row["state"], row["value"]) for row in charges(self.org)}
        self.assertEqual(rows, {"pay_1": ("Mensalidade", "paid", Decimal("29.9")), "pay_2": ("Mensalidade", "overdue", Decimal("29.9")),
                                "up": ("Diferença", "paid", Decimal("8.5"))})
        self.client.force_login(self.user)
        page = self.client.get(reverse("billing:plan"))
        self.assertContains(page, "Vencida")
        self.assertContains(page, "R$ 8,50")

    def test_the_administrator_compares_and_corrects_only_when_asked(self):
        self.pay()
        admin = get_user_model().objects.create_superuser(username="chefe", password="x", email="chefe@example.com")
        self.client.force_login(admin)
        url = reverse("system-organization", args=[self.org.pk])
        self.update_subscription_value.reset_mock()
        with patch("apps.billing.asaas.subscription", return_value={"status": "ACTIVE", "value": 14.9}):
            self.assertFalse(compare(self.account)["ok"])
            self.assertContains(self.client.post(url, {"action": "billing_check"}), "Corrigir próxima cobrança")
            self.update_subscription_value.assert_not_called()
            self.client.post(url, {"action": "billing_fix"})
        self.assertEqual(self.update_subscription_value.call_args.args[:2], ("sub_1", Decimal("29.90")))
        with patch("apps.billing.asaas.subscription", return_value={"status": "ACTIVE", "value": 29.9}):
            self.assertTrue(compare(self.account)["ok"])

    def test_the_first_charge_is_the_total_of_the_page(self):
        account = account_for(self.org)
        BillingAccount.objects.filter(pk=account.pk).update(link_id="", link_url="", link_limit=None)
        node = Node.objects.create(name="n", organization=self.org)
        Account.objects.create(node=node, label="L", email="l@example.com", password_enc="x", organization=self.org, platform_proxies=True)
        self.client.force_login(self.user)
        with patch("apps.billing.asaas.create_payment_link", return_value=("lnk_n", "https://sandbox.asaas.com/c/n")) as create:
            self.client.post(reverse("billing:plan"), {"limit": "10"})
            self.assertEqual(create.call_args.kwargs["value"], Decimal("34.80"))
            self.assertIn("proxies para 1 conta", create.call_args.kwargs["addons"])
            self.client.post(reverse("billing:plan"), {"limit": "10"})
            self.assertEqual(create.call_count, 1)                                            # the same link
            Account.objects.filter(organization=self.org).update(platform_proxies=False)
            with patch("apps.billing.asaas.delete_payment_link"):
                self.client.post(reverse("billing:plan"), {"limit": "10"})
            self.assertEqual(create.call_args.kwargs["value"], Decimal("29.90"))              # what is on changed: another link
