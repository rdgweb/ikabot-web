"""N-298: a proxy never goes from one lobby to another; on-demand reservation; the proxies' history."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.billing.models import BillingAccount
from apps.billing.services import account_for
from apps.orgs import scope
from apps.orgs.models import Membership, Organization
from apps.orgs.services import default_organization

from . import maintenance, ownership, platform
from .models import AccountProxyReservation, ProxyPeriod, ProxyProfile
from .services import reserve_lobby_proxies

SYNC_OK = {"success": True, "total": 0, "created": 0, "updated": 0, "deactivated": 0, "error": ""}


class OwnershipTests(TestCase):
    def setUp(self):
        cache.delete(maintenance.LOCK_KEY)
        self.platform = default_organization()
        self.token = scope.activate(self.platform)
        self.node = Node.objects.create(name="srv-01", active=True, agent_last_seen_at=timezone.now())
        self.rho = Account.objects.create(node=self.node, label="rho2307", email="rho@example.com", password_enc="x")
        self.aplic = Account.objects.create(node=self.node, label="aplic.pmg", email="ap@example.com", password_enc="x")
        self.n = 0

    def tearDown(self):
        scope.deactivate(self.token)

    def proxy(self, latency=100, ok=True, active=True, address=None):
        self.n += 1
        return ProxyProfile._base_manager.create(
            organization=self.platform, provider="webshare", webshare_id=f"w{self.n}",
            address=address or f"203.0.113.{self.n}", port=8000 + self.n, active=active,
            last_test_status=ok, last_test_latency_ms=latency)

    def mine(self, account):
        return [r.proxy_profile for r in AccountProxyReservation._base_manager.filter(account=account).order_by("created_at")]

    def test_one_proxy_on_demand_and_a_second_only_when_it_fails(self):
        fast, slow, spare = self.proxy(50), self.proxy(90), self.proxy(120)
        self.assertEqual(reserve_lobby_proxies(account=self.rho), [fast])
        self.assertEqual(reserve_lobby_proxies(account=self.rho), [fast])            # nothing new while it works
        fast.refresh_from_db()
        self.assertEqual((fast.owner_account_id, fast.owned_since is not None), (self.rho.pk, True))
        ProxyProfile._base_manager.filter(pk=fast.pk).update(last_test_status=False)
        self.assertEqual(reserve_lobby_proxies(account=self.rho), [slow])            # the first failed: the 2nd comes
        self.assertEqual(self.mine(self.rho), [slow])                                # 1 in use; the failing one is parked
        fast.refresh_from_db()
        self.assertEqual(fast.owner_account_id, self.rho.pk)                         # ...and still its own
        self.assertEqual(reserve_lobby_proxies(account=self.aplic), [spare])

    def test_the_agent_endpoint_hands_one_proxy_on_demand(self):
        fast, slow = self.proxy(50), self.proxy(90)
        key = self.node.new_agent_token

        def ask():
            response = self.client.post(f"/api/agent/accounts/{self.rho.pk}/lobby-proxies/", {"limit": 3},
                                        content_type="application/json", HTTP_X_AGENT_TOKEN=key,
                                        HTTP_X_AGENT_NODE_ID=str(self.node.pk))
            self.assertEqual(response.status_code, 200, response.content)
            return [item["id"] for item in response.json()["proxies"]]

        self.assertEqual(ask(), [fast.pk])
        ProxyProfile._base_manager.filter(pk=fast.pk).update(last_test_status=False)
        self.assertEqual(ask(), [slow.pk])

    def test_a_freed_proxy_never_goes_to_another_lobby_and_comes_back_to_its_owner(self):
        first, other = self.proxy(50), self.proxy(90)
        reserve_lobby_proxies(account=self.rho)
        AccountProxyReservation._base_manager.filter(proxy_profile=first).delete()   # freed (as maintenance used to)
        first.refresh_from_db()
        self.assertEqual(first.owner_account_id, self.rho.pk)
        self.assertEqual(reserve_lobby_proxies(account=self.aplic), [other])         # never rho's, though faster
        self.assertEqual(reserve_lobby_proxies(account=self.rho), [first])           # its own comes back first
        self.assertEqual(list(ownership.free_pool(self.platform.pk)), [])

    def test_an_address_another_lobby_left_through_is_never_offered(self):
        from apps.diplomacy.models import ExitIPRecord

        used = self.proxy(30, address="198.51.100.150")
        fresh = self.proxy(90)
        ga = GameAccount.objects.create(account=self.rho, name="HAVIT", lobby_account_id=1, server_id="s78-br",
                                        server_language="br", server_number=78)
        now = timezone.now()
        ExitIPRecord.objects.create(game_account=ga, account=self.rho, ip="198.51.100.150", proxy_label="P999",
                                    first_seen=now - timedelta(days=30), last_seen=now - timedelta(days=20))
        self.assertEqual(reserve_lobby_proxies(account=self.aplic), [fresh])
        AccountProxyReservation._base_manager.all().delete()
        ProxyProfile._base_manager.filter(pk=fresh.pk).update(last_test_status=False)
        self.assertEqual(reserve_lobby_proxies(account=self.rho), [used])            # rho's own address: fine

    def test_maintenance_parks_instead_of_handing_out_and_replaces_with_one(self):
        dead = [self.proxy(50), self.proxy(60)]
        for proxy in dead:
            AccountProxyReservation._base_manager.create(account=self.rho, proxy_profile=proxy)
        spares = [self.proxy(70), self.proxy(80), self.proxy(90)]

        def probe(url, timeout=8):
            bad = any(f"{p.address}:" in url for p in dead)
            return {"success": not bad, "ip": "", "latency_ms": 70, "error": "proxy recusou (407)" if bad else ""}

        with patch("apps.proxy.services.sync_webshare", return_value=SYNC_OK), patch.object(maintenance, "probe_proxy", side_effect=probe):
            maintenance.run_proxy_maintenance(reason="teste")
        self.assertEqual(len(self.mine(self.rho)), 1)
        self.assertIn(self.mine(self.rho)[0], spares)
        for proxy in dead:
            proxy.refresh_from_db()
            self.assertEqual(proxy.owner_account_id, self.rho.pk)                    # parked, still rho's
        ProxyProfile._base_manager.filter(pk__in=[p.pk for p in dead]).update(last_test_status=True)
        self.assertNotIn(dead[0], reserve_lobby_proxies(account=self.aplic))

    def test_a_node_gets_its_own_back_or_one_never_used(self):
        owned_by_lobby = self.proxy(10)
        AccountProxyReservation._base_manager.create(account=self.rho, proxy_profile=owned_by_lobby)
        AccountProxyReservation._base_manager.filter(proxy_profile=owned_by_lobby).delete()
        fresh = self.proxy(80)
        self.assertEqual(ownership.pick_for_node(self.node), fresh)

    def test_the_history_keeps_addresses_and_holders(self):
        proxy = self.proxy(50)
        reserve_lobby_proxies(account=self.rho)
        proxy.address = "203.0.113.200"                                              # the provider rotated it
        proxy.save()
        AccountProxyReservation._base_manager.filter(proxy_profile=proxy).delete()
        periods = list(ProxyPeriod._base_manager.filter(proxy=proxy).order_by("started_at", "pk"))
        self.assertEqual([(p.state, p.address, p.account_label) for p in periods], [
            ("free", "203.0.113.1", ""), ("reserved", "203.0.113.1", "rho2307"),
            ("reserved", "203.0.113.200", "rho2307"), ("parked", "203.0.113.200", "rho2307")])
        self.assertEqual(sum(1 for p in periods if p.ended_at is None), 1)

    def test_release_makes_it_free_again(self):
        proxy = self.proxy(50)
        reserve_lobby_proxies(account=self.rho)
        AccountProxyReservation._base_manager.filter(proxy_profile=proxy).delete()
        self.assertTrue(ownership.release(proxy))
        self.assertEqual(reserve_lobby_proxies(account=self.aplic), [proxy])
        self.assertFalse(ownership.release(proxy))                                   # in use: not released

    def test_the_past_comes_from_the_ip_history(self):
        from apps.diplomacy.models import ExitIPRecord

        p218, p134 = self.proxy(50), self.proxy(60)
        ga_rho = GameAccount.objects.create(account=self.rho, name="HAVIT", lobby_account_id=1, server_id="s78-br",
                                            server_language="br", server_number=78)
        ga_ap = GameAccount.objects.create(account=self.aplic, name="Carcereiro", lobby_account_id=2, server_id="s78-br",
                                           server_language="br", server_number=78)
        now = timezone.now()
        ExitIPRecord.objects.create(game_account=ga_rho, account=self.rho, ip=p218.address, proxy_label=f"P{p218.pk}",
                                    first_seen=now - timedelta(days=50), last_seen=now - timedelta(days=30))
        ExitIPRecord.objects.create(game_account=ga_ap, account=self.aplic, ip=p218.address, proxy_label=f"P{p218.pk}",
                                    first_seen=now - timedelta(days=10), last_seen=now - timedelta(days=3))
        ExitIPRecord.objects.create(game_account=ga_rho, account=self.rho, ip="198.51.100.9", proxy_label=f"P{p134.pk}",
                                    first_seen=now - timedelta(days=40), last_seen=now - timedelta(days=35))
        AccountProxyReservation._base_manager.create(account=self.aplic, proxy_profile=p218)
        ProxyProfile._base_manager.filter(pk=p218.pk).update(owner_account=None, owned_since=None)    # as before N-298
        counts = ownership.import_history(now)
        self.assertEqual((counts["periods"], counts["owned"]), (3, 2))
        p218.refresh_from_db()
        p134.refresh_from_db()
        self.assertEqual(p218.owner_account_id, self.aplic.pk)                       # stays with whoever has it now
        self.assertEqual(p134.owner_account_id, self.rho.pk)                         # used before: parked, rho's
        self.assertEqual(ownership.import_history(now)["skipped"], True)


@override_settings(ASAAS_API_KEY="k", ASAAS_SANDBOX=True)
class LendingTests(TestCase):
    def setUp(self):
        from apps.billing.services import set_billing_open

        set_billing_open(True)
        cache.clear()
        self.platform = default_organization()
        for i in range(20):
            ProxyProfile._base_manager.create(organization=self.platform, provider="webshare", webshare_id=f"w{i}",
                                              address=f"10.0.0.{i}", port=8000 + i, active=True, last_test_status=True,
                                              last_test_latency_ms=100 + i)
        self.org = Organization.objects.create(name="Blood", slug="blood")
        node = Node.objects.create(name="agente-cliente", organization=self.org, transport="https")
        self.account = Account._base_manager.create(node=node, label="Conta cliente", email="c@example.com",
                                                    password_enc="x", organization=self.org)
        other_org = Organization.objects.create(name="Outra", slug="outra")
        self.other = Account._base_manager.create(node=Node.objects.create(name="n2", organization=other_org),
                                                  label="Outra conta", email="o@example.com", password_enc="x",
                                                  organization=other_org)

    def test_given_back_proxies_stay_with_the_account_and_are_never_lent_to_another(self):
        lent = {p.pk for p in platform.lend(self.account, 3)}
        platform.end(self.account)
        back = ProxyProfile._base_manager.filter(pk__in=lent)
        self.assertTrue(all(p.organization_id == self.platform.pk and p.lent_to_id is None for p in back))
        self.assertTrue(all(p.owner_account_id == self.account.pk for p in back))
        self.assertFalse(platform.platform_free().filter(pk__in=lent).exists())
        self.assertFalse({p.pk for p in platform.lend(self.other, 3)} & lent)
        self.assertEqual({p.pk for p in platform.lend(self.account, 3)}, lent)        # the same ones come back


class PagesTests(TestCase):
    def setUp(self):
        self.platform = default_organization()
        self.token = scope.activate(self.platform)
        self.node = Node.objects.create(name="srv-01")
        self.rho = Account.objects.create(node=self.node, label="rho2307", email="rho@example.com", password_enc="x")
        self.aplic = Account.objects.create(node=self.node, label="aplic.pmg", email="ap@example.com", password_enc="x")
        self.p1 = ProxyProfile.objects.create(address="203.0.113.28", port=8001, active=True, last_test_status=True,
                                              last_test_latency_ms=50)
        self.p2 = ProxyProfile.objects.create(address="203.0.113.118", port=8002, active=True, last_test_status=True,
                                              last_test_latency_ms=60)
        reserve_lobby_proxies(account=self.rho)                                      # the fastest, p1
        AccountProxyReservation.objects.filter(proxy_profile=self.p1).delete()       # parked, still rho's
        AccountProxyReservation.objects.create(account=self.rho, proxy_profile=self.p2)
        ProxyPeriod.objects.create(proxy=self.p1, proxy_label=f"P{self.p1.pk}", organization=self.platform,
                                   address=self.p1.address, port=8001, state="reserved", account=self.aplic,
                                   account_label="aplic.pmg", started_at=timezone.now() - timedelta(days=60),
                                   ended_at=timezone.now() - timedelta(days=50), source="import")
        self.customer = Organization.objects.create(name="Blood", slug="blood")
        self.theirs = ProxyProfile._base_manager.create(organization=self.customer, address="192.0.2.7", port=3128,
                                                        active=True, last_test_status=True)
        user = get_user_model().objects.create_user("op", password="x", is_superuser=True, is_staff=True)
        Membership.objects.get_or_create(user=user, organization=self.platform)
        self.client.force_login(user)

    def tearDown(self):
        scope.deactivate(self.token)

    def test_the_platform_page_shows_everything_masked_with_owners_and_history(self):
        html = self.client.get("/proxy/").content.decode()
        self.assertNotIn(f"P{self.p1.pk} passou por 2 lobbies", html)                # N-391: 50 days ago is history
        self.assertIn(">2 lobbies</span>", html)
        self.assertIn("•••.•••.•••.28", html)
        self.assertNotIn("203.0.113.28", html)
        self.assertIn(f"P{self.theirs.pk}", html)                                    # a customer's own proxy
        self.assertIn(">Blood<", html)
        self.assertIn('title="do cliente: só ver"', html)
        self.assertIn("parado", html)
        self.assertIn("do Histórico de IP", html)
        self.assertIn(f"/proxy/{self.p1.pk}/release/", html)
        self.assertIn("203.0.113.28", self.client.get("/proxy/?full=1").content.decode())
        self.assertNotIn("203.0.113.118", self.client.get("/proxy/?tab=free").content.decode())

    def test_filters_and_actions_only_redraw_the_board(self):
        html = self.client.get("/proxy/").content.decode()
        self.assertIn('id="px-board" hx-target="#px-board" hx-select="#px-board"', html)
        self.assertIn('hx-get="/proxy/?tab=free"', html)
        # the tabs redraw only the table; the page keeps its height while the list is shorter
        self.assertIn('id="px-table" class="px-card"', html)
        self.assertIn('hx-target="#px-table" hx-select="#px-table" hx-indicator="#px-table"', html)
        self.assertIn("htmx:beforeSwap", html)
        self.assertNotIn("location.reload", html)
        partial = self.client.get("/proxy/?tab=parked", HTTP_HX_REQUEST="true").content.decode()
        self.assertIn('id="px-board"', partial)
        self.assertIn('id="px-table"', partial)
        response = self.client.post(f"/proxy/{self.p2.pk}/delete/")
        self.assertNotIn("HX-Redirect", response)
        self.assertIn("proxyTableRefresh", response["HX-Trigger"])

    def test_release_from_the_page(self):
        response = self.client.post(f"/proxy/{self.p1.pk}/release/")
        self.assertEqual(response.status_code, 204)
        self.p1.refresh_from_db()
        self.assertIsNone(self.p1.owned_since)
        self.assertEqual(reserve_lobby_proxies(account=self.aplic), [self.p1])

    def test_the_organization_page_shows_where_each_proxy_is_and_its_past(self):
        html = self.client.get("/organizacao/proxies/").content.decode()
        self.assertIn(f"1º P{self.p2.pk}", html)
        self.assertIn("1º da conta rho2307 · em uso", html)
        self.assertIn("parado · fica com rho2307", html)
        self.assertIn("endereços que ele já teve", html)


class PreviewTests(TestCase):
    """N298_PREVIEW=1: the real pages with example data, written to hub_v2/.tmp_n298/ (never in CI)."""
    setUp, tearDown = PagesTests.setUp, PagesTests.tearDown

    def test_preview(self):
        import os
        from pathlib import Path

        if not os.environ.get("N298_PREVIEW"):
            self.skipTest("only on demand")
        now = timezone.now()
        node2 = Node.objects.create(name="srv-02")
        rdg = Account.objects.create(node=node2, label="rdg.playgame", email="rdg@example.com", password_enc="x")
        for i, name in enumerate(["NexX", "ScorpiO", "Totem"]):
            GameAccount.objects.create(account=rdg, name=name, lobby_account_id=10 + i, server_id="s78-br",
                                       server_language="br", server_number=78)
        extra = [ProxyProfile.objects.create(address=f"198.51.100.{10 + i}", port=9000 + i, active=True, country_code="BR",
                                             last_test_status=True, last_test_latency_ms=120 + 7 * i) for i in range(12)]
        AccountProxyReservation.objects.create(account=rdg, proxy_profile=extra[0])
        AccountProxyReservation.objects.create(account=rdg, proxy_profile=extra[1])
        ProxyProfile.objects.filter(pk=extra[1].pk).update(last_test_status=False)
        p = extra[2]
        AccountProxyReservation.objects.create(account=rdg, proxy_profile=p)
        p.address = "198.51.100.64"
        p.save()
        AccountProxyReservation._base_manager.filter(proxy_profile=p).delete()
        extra[3].assigned_node = node2
        extra[3].save()
        ProxyPeriod.objects.filter(proxy=self.p1, source="import").update(started_at=now - timedelta(days=54), ended_at=now - timedelta(days=31))
        out = Path(__file__).resolve().parents[2] / ".tmp_n298"
        out.mkdir(exist_ok=True)
        (out / "real.html").write_text(self.client.get("/proxy/").content.decode(), encoding="utf-8")
        (out / "org.html").write_text(self.client.get("/organizacao/proxies/").content.decode(), encoding="utf-8")


class OnDemandProxiesTests(TestCase):
    """N-327: a lobby starts with one proxy; the second and third come only on demand, and stay its own."""

    def setUp(self):
        from django.core.cache import cache

        from apps.accounts.models import Account, Node
        from apps.orgs.services import default_organization
        from apps.proxy.models import ProxyProfile

        cache.clear()
        org = default_organization()
        self.account = Account._base_manager.create(node=Node.objects.create(name="no-n327"), label="Lobby", email="l@example.com",
                                                    password_enc="x", organization=org)
        self.other = Account._base_manager.create(node=Node.objects.create(name="no-n327-b"), label="Outro", email="o@example.com",
                                                  password_enc="x", organization=org)
        self.pool = [ProxyProfile._base_manager.create(organization=org, address=f"10.9.0.{i}", port=8000 + i, active=True,
                                                       last_test_status=True, last_test_latency_ms=i) for i in range(1, 6)]

    def _ask(self, failed=None, test_ok=False):
        from unittest.mock import patch

        from apps.proxy.services import reserve_lobby_proxies

        with patch("apps.proxy.services.test_proxy", return_value={"success": test_ok}):
            return reserve_lobby_proxies(account=self.account, failed=failed)

    def _reserved(self):
        from apps.proxy.models import AccountProxyReservation

        return list(AccountProxyReservation._base_manager.filter(account=self.account).values_list("proxy_profile_id", flat=True))

    def test_one_at_first_and_asking_again_does_not_add(self):
        first = self._ask()
        self.assertEqual(len(first), 1)
        self.assertEqual(len(self._ask()), 1)
        self.assertEqual(len(self._reserved()), 1)

    def test_a_failure_the_hub_confirms_brings_the_next_one_and_parks_the_first(self):
        first = self._ask()[0]
        now = self._ask(failed=[first.proxy_url])
        self.assertEqual(len(now), 1)
        self.assertNotEqual(now[0].pk, first.pk)
        self.assertEqual(set(self._reserved()), {now[0].pk})                    # 1 in use; the first is parked, never another's
        first.refresh_from_db()
        self.assertEqual(first.owner_account_id, self.account.pk)

    def test_a_failure_the_hub_does_not_see_needs_a_second_report(self):
        first = self._ask()[0]
        self.assertEqual([p.pk for p in self._ask(failed=[first.proxy_url], test_ok=True)], [first.pk])
        self.assertEqual(len(self._reserved()), 1)
        second = self._ask(failed=[first.proxy_url], test_ok=True)
        self.assertNotEqual(second[0].pk, first.pk)
        self.assertEqual(self._reserved(), [second[0].pk])                     # the first is parked

    def test_never_more_than_three_and_never_another_lobbys_proxy(self):
        from apps.proxy.models import AccountProxyReservation

        AccountProxyReservation._base_manager.create(account=self.other, proxy_profile=self.pool[0])
        for _ in range(5):
            current = self._ask()
            self._ask(failed=[p.proxy_url for p in current])
        from apps.proxy.models import ProxyProfile

        reserved = self._reserved()
        self.assertLessEqual(len(reserved), 1)
        held = ProxyProfile._base_manager.filter(owner_account=self.account, active=True).values_list("pk", flat=True)
        self.assertLessEqual(len(set(held) | set(reserved)), 3)               # in use + parked, never past 3
        self.assertNotIn(self.pool[0].pk, reserved)

    def test_a_report_about_a_proxy_that_is_not_the_lobbys_is_ignored(self):
        self._ask()
        self._ask(failed=[self.pool[4].proxy_url])
        self.assertEqual(len(self._reserved()), 1)


class WebshareReplacementTests(TestCase):
    """N-328: Webshare replaces a lobby's failed proxy or a stuck one, within the month's allowance."""

    def setUp(self):
        from django.core.cache import cache

        from apps.accounts.models import Account, Node
        from apps.orgs.services import default_organization
        from apps.proxy.models import AccountProxyReservation, ProxyProfile

        cache.clear()
        org = default_organization()
        self.account = Account._base_manager.create(node=Node.objects.create(name="no-n328"), label="Lobby", email="r@example.com",
                                                    password_enc="x", organization=org)
        self.proxies = [ProxyProfile._base_manager.create(organization=org, address=f"10.8.0.{i}", port=9000 + i, active=True,
                                                          last_test_status=True, webshare_id=str(500 + i)) for i in range(1, 5)]
        AccountProxyReservation._base_manager.create(account=self.account, proxy_profile=self.proxies[0])
        AccountProxyReservation._base_manager.create(account=self.account, proxy_profile=self.proxies[1])

    def _client(self, available=10):
        from unittest.mock import MagicMock

        client = MagicMock()
        client.subscription_plan.return_value = {"id": 7, "proxy_replacements_total": 10, "proxy_replacements_used": 10 - available,
                                                 "proxy_replacements_available": available,
                                                 "period_start": "2026-12-10T00:00:00Z", "period_end": "2027-01-09T00:00:00Z"}
        client.replace_proxies.return_value = {"id": 99, "state": "validating"}
        client.replacement.return_value = {"id": 99, "state": "completed"}
        return client

    def _run(self, client):
        from unittest.mock import patch

        from apps.proxy import replacement

        report = {}
        with patch("core.webshare.WebshareClient", return_value=client), \
             patch("apps.settings_app.views._get_encrypted_setting", return_value="k"), \
             patch("apps.proxy.services.sync_webshare") as sync, patch("time.sleep"):
            replacement.run(report)
        return report, sync

    def test_a_failed_lobby_proxy_is_replaced_while_the_lobby_has_another(self):
        from unittest.mock import patch

        from apps.proxy.models import ProxyReplacement
        from apps.proxy.services import reserve_lobby_proxies

        with patch("apps.proxy.services.test_proxy", return_value={"success": False}):
            reserve_lobby_proxies(account=self.account, failed=[self.proxies[0].proxy_url])
        item = ProxyReplacement._base_manager.get()
        self.assertEqual((item.reason, item.state, item.account_id), ("login", "queued", self.account.pk))
        client = self._client()
        report, sync = self._run(client)
        client.replace_proxies.assert_called_once_with(["10.8.0.1"], country="BR", plan_id=7)
        item.refresh_from_db()
        self.assertEqual(item.state, "completed")
        sync.assert_called()
        self.assertEqual(report["webshare_quota"]["available"], 10)

    def test_the_manual_margin_is_always_kept(self):
        from apps.proxy.models import ProxyReplacement
        from apps.proxy.replacement import queue

        queue(self.proxies[0], reason=ProxyReplacement.LOGIN, account=self.account)
        client = self._client(available=3)
        report, _ = self._run(client)
        client.replace_proxies.assert_not_called()
        self.assertIn("margem", report["replacements"]["held"])

    def test_a_node_proxy_and_a_lobbys_only_working_proxy_are_never_replaced(self):
        from apps.proxy.models import ProxyReplacement
        from apps.proxy.replacement import queue

        node = self.account.node
        self.proxies[2].assigned_node = node
        self.proxies[2].save(update_fields=["assigned_node"])
        self.assertIsNone(queue(self.proxies[2], reason=ProxyReplacement.STUCK))
        self.proxies[1].last_test_status = False                    # the lobby's other one fails too
        self.proxies[1].save(update_fields=["last_test_status"])
        queue(self.proxies[0], reason=ProxyReplacement.LOGIN, account=self.account)
        self.proxies[0].last_test_status = True
        self.proxies[0].save(update_fields=["last_test_status"])
        ProxyProfile = type(self.proxies[0])
        ProxyProfile._base_manager.filter(pk=self.proxies[0].pk).update(last_test_status=False)
        client = self._client()
        self._run(client)
        client.replace_proxies.assert_not_called()                  # nothing else works for the lobby: keep it

    def test_a_stuck_proxy_waits_a_day_and_leaves_the_line_if_it_recovers(self):
        from datetime import timedelta

        from django.utils import timezone

        from apps.proxy.models import ProxyReplacement

        stuck = self.proxies[3]
        type(stuck)._base_manager.filter(pk=stuck.pk).update(owner_account=self.account, owned_since=timezone.now(), last_test_status=False)
        client = self._client()
        self._run(client)
        client.replace_proxies.assert_not_called()                  # queued, not a day yet
        item = ProxyReplacement._base_manager.get(proxy=stuck)
        type(item)._base_manager.filter(pk=item.pk).update(created_at=timezone.now() - timedelta(hours=25))
        self._run(client)
        client.replace_proxies.assert_called_once()


class ReplacedProxyHistoryLineTests(OwnershipTests):
    """A proxy another lobby holds shows "→ hoje de" on the lobby that used it, until it is replaced (N-328)."""

    def _left(self, active):
        from .board import board_context
        proxy = self.proxy(active=active)
        ProxyPeriod._base_manager.create(proxy=proxy, proxy_label=f"P{proxy.pk}", address=proxy.address,
                                         account=self.rho, state=ProxyPeriod.RESERVED,
                                         started_at=timezone.now() - timezone.timedelta(days=30),
                                         ended_at=timezone.now() - timezone.timedelta(days=20))
        proxy.owner_account = self.aplic
        proxy.owned_since = timezone.now() - timezone.timedelta(days=5)
        proxy.save(update_fields=["owner_account", "owned_since"])
        AccountProxyReservation._base_manager.create(account=self.rho, proxy_profile=self.proxy())
        return proxy, {c["account"].label: c for c in board_context()["lobby_cards"]}

    def test_a_proxy_still_in_the_list_shows_where_it_went(self):
        proxy, cards = self._left(active=True)
        self.assertEqual(cards["rho2307"]["left"], [{"label": f"P{proxy.pk}", "now": "aplic.pmg"}])

    def test_a_replaced_proxy_is_nobodys_any_more(self):
        proxy, cards = self._left(active=False)
        self.assertEqual(cards["rho2307"]["left"], [])
