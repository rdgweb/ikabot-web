"""N-301: accounts of one agent never share a way out when one of them has its own."""
import json

from django.test import TestCase

from apps.accounts.models import Account, Node
from apps.proxy.models import AccountProxyReservation, ProxyProfile
from core.auth.tokens import hash_agent_token


class OnlyOwnTests(TestCase):
    def setUp(self):
        self.node = Node.objects.create(name="pc", transport="https", agent_token_hash=hash_agent_token("t"))
        self.a = self.account("a")

    def account(self, name):
        return Account.objects.create(node=self.node, label=name, email=f"{name}@example.com", password_enc="x")

    def proxy(self, n, account=None, node=None, ok=True):
        proxy = ProxyProfile.objects.create(address=f"192.0.2.{n}", port=80, username="u", password_enc="p", last_test_status=ok, assigned_node=node)
        if account:
            AccountProxyReservation.objects.create(account=account, proxy_profile=proxy)
        return proxy

    def answer(self, account):
        reply = self.client.post(f"/api/agent/accounts/{account.pk}/lobby-proxies/", json.dumps({}), content_type="application/json",
                                 HTTP_AUTHORIZATION="Bearer t", HTTP_X_AGENT_NODE_ID=str(self.node.pk), HTTP_X_AGENT_TOKEN="t")
        self.assertEqual(reply.status_code, 200, reply.content[:200])
        return reply.json()

    def test_one_account_keeps_the_agents_proxy(self):
        self.proxy(1, self.a, self.node)
        self.assertFalse(self.answer(self.a)["only_own"])

    def test_two_accounts(self):
        b, c = self.account("b"), self.account("c")
        self.proxy(1, self.a, self.node)
        self.proxy(2, b)
        found = [self.answer(who) for who in (self.a, b)]
        self.assertTrue(all(item["only_own"] for item in found))
        urls = [[p["address"] for p in item["proxies"]] for item in found]
        self.assertEqual(urls, [["192.0.2.1"], ["192.0.2.2"]])
        self.assertTrue(self.answer(c)["only_own"])                 # none of its own: waits, never leaves through a's

    def test_a_computer_without_proxies_stays_as_it_was(self):
        self.assertFalse(self.answer(self.a)["only_own"])
        self.assertFalse(self.answer(self.account("b"))["only_own"])
