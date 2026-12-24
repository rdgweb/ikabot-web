"""N-301, N-260, N-226: quotas of an organization, the machine a new agent goes to, and the reservation before the account."""
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.accounts import platform_agent, platform_hosts, platform_reserve
from apps.accounts.models import Account, AgentProvisionRequest, DockerHost, GameAccount, Node, PlatformHostSample, PlatformReservation
from apps.billing import quotas
from apps.billing.services import account_for, set_agent_addon, set_proxy_addon
from apps.orgs.models import Organization
from apps.orgs.services import default_organization
from apps.orgs.tests_system import Base
from apps.proxy.models import AccountProxyReservation, ProxyProfile
from apps.proxy.platform import platform_free
from apps.settings_app.utils import set_setting

GIB = 1024**3


class Case(Base):
    def lobby(self, label, org=None, node=None):
        return Account._base_manager.create(node=node or self.node, label=label, email=f"{label}@example.com", password_enc="x",
                                            organization=org or self.org)

    def on(self, account):
        billing = account_for(account.organization)
        outcome = set_proxy_addon(billing, account, True)
        return set_agent_addon(billing, account, True) if outcome["ok"] else outcome

    def machine(self, name, limit=None, **extra):
        return DockerHost._base_manager.create(name=name, organization=default_organization(), last_seen_at=timezone.now(),
                                               platform_limit=limit, **extra)

    def measure(self, host, *, ram=6, disk=60, load=0.5, age=0):
        now = timezone.now() - timedelta(minutes=age)
        PlatformHostSample._base_manager.bulk_create(PlatformHostSample(
            host=host, recorded_at=now - timedelta(minutes=15 * i), cpu_count=4, running_containers=9, memory_bytes=8 * GIB,
            ikahub={"headroom": {"available_memory_bytes": int(ram * GIB), "load_15m": load, "disk_total_bytes": 100 * GIB,
                                 "disk_free_bytes": int(disk * GIB)}}) for i in range(90))


class QuotaTests(Case):
    def test_a_trial_takes_only_its_number_and_what_is_on_stays(self):
        set_setting(quotas.TRIAL_LOBBIES_KEY, "2")
        self.assertTrue(self.on(self.account)["ok"])
        second, third = self.lobby("dois"), self.lobby("tres")
        self.assertTrue(set_proxy_addon(self.billing, second, True)["ok"])     # proxies alone count too
        self.assertTrue(set_agent_addon(self.billing, second, True)["ok"])     # the same account, once
        refused = set_proxy_addon(self.billing, third, True)
        self.assertFalse(refused["ok"])
        self.assertIn("Limite de 2 contas", refused["reason"])
        self.assertIn("Limite de 2 contas", platform_agent.why_not(third))
        set_setting(quotas.TRIAL_LOBBIES_KEY, "1")                             # lowered: nothing on is switched off
        self.assertTrue(self.on(second)["ok"])
        self.assertEqual(quotas.platform_in_use(self.org), 2)

    def test_the_administrator_sets_one_organization_and_a_plan_has_no_limit(self):
        self.assertEqual(quotas.platform_limit(self.org), quotas.TRIAL_LOBBIES)
        self.billing.status = "exempt"
        self.billing.save()
        self.assertIsNone(quotas.platform_limit(self.org))
        admin = self._admin()
        self.client.force_login(admin)
        url = reverse("system-organization", args=[self.org.pk])
        self.client.post(url, {"action": "lobby_limit", "lobbies": "0"})
        self.assertEqual(quotas.platform_limit(self.org), 0)
        self.assertIn("não estão liberados", quotas.platform_refusal(self.org, self.account))
        self.assertContains(self.client.get(url), "0 de 0")
        self.client.post(url, {"action": "lobby_limit_off"})
        self.assertIsNone(quotas.platform_limit(self.org))

    def _admin(self):
        from django.contrib.auth import get_user_model

        return get_user_model().objects.create_superuser(username="chefe", password="x", email="chefe@example.com")

    def test_a_sub_account_the_game_unblocks_does_not_go_over_the_plan(self):
        from apps.accounts.services.discover_service import sync_game_accounts

        for number in range(1, 5):
            GameAccount._base_manager.create(account=self.account, lobby_account_id=number, server_id="s1-br", server_number=1, active=True)
        blocked = GameAccount._base_manager.create(account=self.account, lobby_account_id=9, server_id="s1-br", server_number=1, active=True, blocked=True)
        sync_game_accounts(str(self.account.pk), [{"lobby_account_id": n, "server_id": "s1-br", "blocked": False} for n in (1, 2, 3, 4, 9)])
        blocked.refresh_from_db()
        self.assertEqual((blocked.blocked, blocked.active), (False, False))
        self.assertEqual(GameAccount._base_manager.filter(active=True).count(), 4)

    def test_an_ended_trial_gives_everything_back_and_takes_nothing_new(self):
        self.assertTrue(self.on(self.account)["ok"])
        self.billing.trial_ends_at = timezone.now() - timedelta(minutes=1)
        self.billing.save()
        from apps.proxy.platform import end_due

        end_due()
        platform_agent.end_due()
        self.account.refresh_from_db()
        self.assertFalse(self.account.platform_agent or self.account.platform_proxies)
        self.assertFalse(self.on(self.lobby("depois"))["ok"])


class HostChoiceTests(Case):
    def test_the_machine_with_the_most_measured_room_and_the_reason_is_kept(self):
        other = self.machine("docker-dois", limit=4)
        self.measure(self.host, disk=10.5)                       # 10 GiB kept: room for 2
        self.measure(other)
        chosen, why = platform_hosts.choose()
        self.assertEqual(chosen, other)
        self.assertIn("docker-plataforma: 2 de 5 (Disco)", why)
        self.assertTrue(self.on(self.account)["ok"])
        order = AgentProvisionRequest._base_manager.get(action="create")
        self.assertEqual(order.docker_host, other)
        self.assertTrue(order.choice.startswith("docker-dois. "))

    def test_offline_in_maintenance_full_and_old_readings(self):
        other = self.machine("docker-dois", limit=4)
        self.measure(other, age=45)                              # old: by its limit, after the measured ones
        self.measure(self.host)
        self.assertEqual(platform_hosts.choose()[0], self.host)
        DockerHost._base_manager.filter(pk=self.host.pk).update(platform_drain=True)
        self.assertEqual(platform_hosts.choose()[0], other)
        DockerHost._base_manager.filter(pk=other.pk).update(last_seen_at=timezone.now() - timedelta(hours=1))
        chosen, why = platform_hosts.choose()
        self.assertIsNone(chosen)
        self.assertIn("em manutenção", why)
        self.assertIn("fora do ar", why)
        self.assertEqual(platform_agent.slots_left(), 0)
        self.assertIn("esgotadas", platform_agent.why_not(self.account))

    def test_a_tie_goes_to_the_emptier_then_to_the_older_machine(self):
        other = self.machine("docker-dois", limit=5)
        self.assertEqual(platform_hosts.choose()[0], self.host)  # same room, same use: the older one
        DockerHost._base_manager.filter(pk=self.host.pk).update(platform_limit=6)
        Node._base_manager.create(name="x", organization=self.org, platform_managed=True, docker_host=self.host)
        self.assertEqual(platform_hosts.choose()[0], other)      # five free in both, one empty

    def test_a_full_disk_refuses_even_under_the_limit(self):
        self.measure(self.host, disk=6)
        self.assertEqual(platform_agent.slots_left(), 0)
        with self.assertRaisesRegex(RuntimeError, "esgotadas"):
            set_proxy_addon(self.billing, self.account, True)
            platform_agent.provision(self.account)

    def test_a_failed_container_frees_its_slot_and_is_tried_on_another_machine(self):
        other = self.machine("docker-dois", limit=1)
        self.assertTrue(self.on(self.account)["ok"])
        order = AgentProvisionRequest._base_manager.get(action="create")
        self.assertEqual(order.docker_host, self.host)

        def answer(action, status):
            job = AgentProvisionRequest._base_manager.filter(action=action, status="queued").get()
            AgentProvisionRequest._base_manager.filter(pk=job.pk).update(status="running")
            platform_agent.finish_request(job.docker_host, job.pk, status, "x")

        answer("create", "failed")
        self.assertEqual(platform_hosts.taken(self.host), 1)     # until Docker confirms nothing was left behind
        answer("remove", "succeeded")
        self.account.refresh_from_db()
        self.assertEqual((platform_hosts.taken(self.host), platform_hosts.taken(other)), (0, 1))
        self.assertEqual(self.account.node.docker_host, other)
        answer("create", "failed")
        answer("remove", "succeeded")
        self.assertEqual(platform_hosts.taken(), 0)
        self.assertEqual(platform_agent.retry_failed(), 1)       # the maintenance run: the third and last time
        answer("create", "failed")
        answer("remove", "succeeded")
        self.assertEqual(platform_agent.retry_failed(), 0)
        self.assertEqual(AgentProvisionRequest._base_manager.filter(action="create").count(), 3)

    def test_the_page_saves_the_limit_and_the_maintenance(self):
        self.client.force_login(QuotaTests._admin(self))
        url = reverse("system-organizations")
        self.measure(self.host)
        self.client.post(url, {"action": "host_limit", "host": self.host.pk, "limit": "7"})
        self.client.post(url, {"action": "host_drain", "host": self.host.pk})
        self.client.post(url, {"action": "trial_lobbies", "lobbies": "3"})
        self.host.refresh_from_db()
        self.assertEqual((self.host.platform_limit, self.host.platform_drain, quotas.trial_lobbies()), (7, True, 3))
        self.assertContains(self.client.get(url), "manutenção")


class SharedAgentTests(Case):
    """N-301: the next accounts go to the agent already there, each one with its own proxy."""

    def two(self):
        self.assertTrue(self.on(self.account)["ok"])
        second = self.lobby("dois")
        self.assertTrue(self.on(second)["ok"])
        self.account.refresh_from_db()
        second.refresh_from_db()
        return second

    def proxies_of(self, account):
        return {row.proxy_profile.proxy_url for row in AccountProxyReservation._base_manager.filter(account=account)}

    def test_two_accounts_one_agent_and_never_the_same_proxy(self):
        second = self.two()
        node = self.account.node
        self.assertEqual((second.node, second.platform_agent_node), (node, node))
        self.assertEqual(AgentProvisionRequest._base_manager.filter(action="create").count(), 1)
        self.assertEqual(platform_agent.running_count(), 1)
        self.assertTrue(self.proxies_of(second))
        self.assertFalse(self.proxies_of(self.account) & self.proxies_of(second))
        self.assertIn(node.proxy, self.proxies_of(self.account))
        second.clean()                                                         # a valid account like any other
        self.assertEqual((platform_agent.shared_agent(self.org), platform_agent.seats_left(self.org)), (node, 2))
        for label in ("tres", "quatro"):
            Account._base_manager.filter(pk=self.lobby(label).pk).update(node=node, platform_agent_node=node, platform_agent=True)
        self.assertIsNone(platform_agent.shared_agent(self.org))               # full: a fifth needs another agent
        self.assertEqual(platform_agent.seats_left(self.org), 0)

    def test_whoever_leaves_does_not_take_the_agent_away(self):
        second = self.two()
        node = self.account.node
        platform_agent.end(self.account)
        node.refresh_from_db()
        self.account.refresh_from_db()
        self.assertTrue(node.active)
        self.assertIn(node.proxy, self.proxies_of(second))
        self.assertNotEqual(self.account.node_id, node.pk)
        self.assertFalse(AgentProvisionRequest._base_manager.filter(action="remove").exists())
        second.delete()                                                        # the last one: now it goes
        self.assertTrue(AgentProvisionRequest._base_manager.filter(action="remove", node_ref=node.pk).exists())

    def test_deleting_one_account_keeps_the_agent_of_the_other(self):
        second = self.two()
        self.account.delete()
        second.refresh_from_db()
        self.assertTrue(second.node.active)
        self.assertIn(second.node.proxy, self.proxies_of(second))

    def test_a_new_account_registered_in_the_form_joins_without_a_slot(self):
        with self.settings(PLATFORM_AGENT_LIMIT=1):
            self.assertTrue(self.on(self.account)["ok"])
            self.assertEqual(platform_agent.slots_left(), 0)
            held = platform_reserve.reserve(self.org, self.tester)             # no machine has room, none is needed
            self.assertEqual((held.joins, platform_agent.running_count()), (Account._base_manager.get(pk=self.account.pk).node, 1))
            self.client.force_login(self.tester)
            with patch("apps.accounts.services.first_login.start"):
                self.client.post(reverse("accounts:account-create"), {
                    "node": held.node.pk, "label": "Nova", "email": "nova@example.com", "password": "segredo123"})
            new = Account._base_manager.get(label="Nova")
            self.assertEqual((new.node, new.platform_agent), (held.joins, True))
            held.refresh_from_db()
            held.node.refresh_from_db()
            self.assertEqual((held.outcome, held.node.active), ("used", False))

    def test_an_old_or_a_very_busy_agent_is_not_shared(self):
        self.assertTrue(self.on(self.account)["ok"])
        node = Account._base_manager.get(pk=self.account.pk).node
        Node._base_manager.filter(pk=node.pk).update(agent_version="0.16.3")
        self.assertIsNone(platform_agent.shared_agent(self.org))
        Node._base_manager.filter(pk=node.pk).update(agent_version="0.16.4")
        self.assertEqual(platform_agent.shared_agent(self.org), node)
        self.billing.status = "active"
        self.billing.paid_until = timezone.now() + timedelta(days=20)
        self.billing.save()
        self.assertEqual(platform_agent.shared_agent(self.org), node)          # the plan shares it too
        with patch("apps.accounts.platform_agent.CHARACTERS_PER_AGENT", 0):
            self.assertIsNone(platform_agent.shared_agent(self.org))           # busy: a new agent, while there is room
            with self.settings(PLATFORM_AGENT_LIMIT=1):
                self.assertEqual(platform_agent.shared_agent(self.org), node)
        self.assertEqual(platform_agent.shared_agent(default_organization()), None)


class ReservationTests(Case):
    def test_the_account_uses_the_slot_and_the_proxy_that_waited(self):
        with self.settings(PLATFORM_AGENT_LIMIT=1):
            held = platform_reserve.reserve(self.org, self.tester)
            proxy = ProxyProfile._base_manager.get(assigned_node=held.node)
            self.assertEqual(proxy.organization, default_organization())      # the customer doesn't see it before
            self.assertEqual((platform_agent.slots_left(), quotas.platform_in_use(self.org)), (0, 1))
            self.assertEqual(platform_reserve.reserve(self.org, self.tester).pk, held.pk)      # resumed, not doubled
            self.client.force_login(self.tester)
            with patch("apps.accounts.services.first_login.start"):
                answer = self.client.post(reverse("accounts:account-create"), {
                    "node": held.node.pk, "label": "Nova", "email": "nova@example.com", "password": "segredo123"})
            self.assertEqual(answer.status_code, 302)
            account = Account._base_manager.get(label="Nova")
            self.assertTrue(account.platform_agent and account.platform_proxies)
            self.assertEqual(AccountProxyReservation._base_manager.get(account=account).proxy_profile, proxy)
            self.assertEqual(account.node.proxy, proxy.proxy_url)
            held.refresh_from_db()
            self.assertEqual(held.outcome, "used")
            self.assertEqual((platform_agent.running_count(), quotas.platform_in_use(self.org)), (1, 1))

    def test_unused_it_ends_and_the_proxy_is_as_new(self):
        before = platform_free().count()
        held = platform_reserve.reserve(self.org)
        self.assertEqual(platform_free().count(), before - 1)
        PlatformReservation._base_manager.filter(pk=held.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(platform_agent.running_count(), 0)       # free at once, even before the maintenance run
        self.assertEqual(platform_reserve.release_expired(), 1)
        self.assertEqual(platform_free().count(), before)
        again = platform_reserve.reserve(self.org)
        self.assertEqual((again.node_id, again.pk == held.pk), (held.node_id, False))

    def test_the_last_slot_goes_to_the_first_and_cancelling_opens_it(self):
        rival = Organization.objects.create(name="Outra", slug="outra")
        with self.settings(PLATFORM_AGENT_LIMIT=1):
            platform_reserve.reserve(self.org)
            with self.assertRaisesRegex(ValueError, "esgotadas"):
                platform_reserve.reserve(rival)
            self.assertFalse(PlatformReservation._base_manager.filter(organization=rival).exists())
            self.client.force_login(self.tester)
            self.assertContains(self.client.get(reverse("accounts:node-list")), "Reservado até")
            self.client.post(reverse("accounts:node-platform"), {"cancel": "1"})
            self.assertEqual(platform_reserve.reserve(rival).organization, rival)

    def test_deleting_the_organization_or_ending_the_trial_gives_the_proxy_back(self):
        before = platform_free().count()
        platform_reserve.reserve(self.org)
        self.billing.trial_ends_at = timezone.now() - timedelta(minutes=1)
        self.billing.save()
        self.assertEqual(platform_reserve.release_expired(), 1)
        self.assertEqual(platform_free().count(), before)
        self.billing.trial_ends_at = timezone.now() + timedelta(days=1)
        self.billing.save()
        held = platform_reserve.reserve(self.org)
        held.node.delete()
        self.assertEqual(platform_free().count(), before)

    def test_the_quota_counts_the_reservation(self):
        set_setting(quotas.TRIAL_LOBBIES_KEY, "1")
        self.assertTrue(self.on(self.account)["ok"])
        with self.assertRaisesRegex(ValueError, "Limite de 1 conta"):
            platform_reserve.reserve(self.org)
