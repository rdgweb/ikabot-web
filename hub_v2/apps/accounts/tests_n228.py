"""N-228: the Windows program — the page that installs it and the updates it asks for."""
import base64
import json
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts import rollout, windows_agent
from apps.accounts.models import AgentUpdateRequest, DockerHost, Node
from apps.jobs.models import Job
from apps.orgs.models import Membership, Organization

ASK = "/api/agent/windows/update/"
NEW = windows_agent.WindowsRelease("0.17.0", "https://github.com/rdgweb/ikabot-web/releases/download/agent-windows-v0.17.0/IkaHubAgente.exe", "a" * 64, 18)


def payload(version, digest="sha256:" + "b" * 64, **more):
    url = f"https://github.com/rdgweb/ikabot-web/releases/download/agent-windows-v{version}/IkaHubAgente.exe"
    return {"tag_name": f"agent-windows-v{version}", "assets": [{"name": "IkaHubAgente.exe", "digest": digest, "size": 18_400_000,
                                                                 "browser_download_url": url, **more}]}


@override_settings(HUB_PUBLIC_URL="https://ikahub.example.com", WINDOWS_AGENT_RELEASES=True)
class WindowsAgentTests(TestCase):
    def setUp(self):
        cache.clear()
        self.org = Organization.objects.create(name="Cliente", slug="cliente")
        self.owner = get_user_model().objects.create_user("dono", password="x")
        Membership.objects.filter(user=self.owner).update(organization=self.org, role="owner")
        self.client.force_login(self.owner)
        now = timezone.now()
        self.node = Node.objects.create(name="meu pc", organization=self.org, transport="https", agent_image="windows-exe",
                                        agent_version="0.16.4", agent_last_seen_at=now, updater_last_seen_at=now)
        self.head = {"HTTP_X_AGENT_TOKEN": self.node.new_agent_token, "HTTP_X_AGENT_NODE_ID": str(self.node.pk)}

    def newest(self, *rows):
        cache.clear()
        with patch("apps.accounts.windows_agent.requests.get", return_value=Mock(json=lambda: list(rows))):
            return windows_agent.release()

    def ask(self, **headers):
        self.client.logout()
        return self.client.get(ASK, {"version": "0.16.4"}, **(headers or self.head))

    def order(self):
        with patch("apps.accounts.windows_agent.release", return_value=NEW):
            self.client.force_login(self.owner)
            return self.client.post(reverse("accounts:node-request-update", args=[self.node.pk]))

    def test_only_a_complete_published_program_counts(self):
        self.assertEqual(self.newest(payload("0.16.9"), payload("0.16.10"), {"tag_name": "v9.0.0", "assets": []}).version, "0.16.10")
        self.assertEqual(self.newest(payload("0.17.0", digest=""), payload("0.16.4")).version, "0.16.4")
        self.assertEqual(self.newest(payload("0.17.0", browser_download_url="https://example.com/x.exe")).version, "")

    def test_the_last_known_program_serves_while_github_does_not_answer(self):
        self.newest(payload("0.16.9"))
        cache.delete(windows_agent.KEY)
        with patch("apps.accounts.windows_agent.requests.get", side_effect=windows_agent.requests.ConnectionError):
            self.assertEqual(windows_agent.release().version, "0.16.9")

    def test_the_page_gives_the_program_and_the_code_once(self):
        url = reverse("accounts:node-deploy", args=[self.node.pk])
        with patch("apps.accounts.windows_agent.release", return_value=NEW):
            self.client.post(reverse("accounts:node-new-key", args=[self.node.pk]))
            page = self.client.get(url)
            code = page.context["link_code"]
            self.assertContains(page, NEW.url)
            self.assertContains(page, code)
            body = code.removeprefix("IKA1-")
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            self.assertEqual((data["h"], data["n"], data["a"]), ("https://ikahub.example.com", str(self.node.pk), "meu pc"))
            self.assertTrue(Node.objects.get(pk=self.node.pk).agent_token_matches(data["k"]))
            again = self.client.get(url)
            self.assertNotContains(again, "IKA1-")
            self.assertContains(again, "Gerar novo código")
        with patch("apps.accounts.windows_agent.release", return_value=windows_agent.WindowsRelease()):
            self.assertNotContains(self.client.get(url), "Baixe e abra")

    def test_an_update_goes_from_the_button_to_the_program_and_back(self):
        self.assertIsNone(self.ask().json()["update"])
        self.assertRedirects(self.order(), reverse("accounts:node-detail", args=[self.node.pk]), fetch_redirect_response=False)
        self.order()
        update = AgentUpdateRequest._base_manager.get()                          # asked twice, one request
        given = self.ask().json()["update"]
        self.assertEqual(given, {"id": str(update.pk), "version": "0.17.0", "url": NEW.url, "sha256": "a" * 64})
        self.assertIsNone(self.ask().json()["update"])                            # handed over once
        answer = {"id": str(update.pk), "status": "failed", "message": "O arquivo baixado não confere com o publicado."}
        self.assertTrue(self.client.post(ASK, answer, content_type="application/json", **self.head).json()["ok"])
        self.assertFalse(self.client.post(ASK, {**answer, "status": "succeeded"}, content_type="application/json", **self.head).json()["ok"])
        self.client.force_login(self.owner)
        with patch("apps.accounts.windows_agent.release", return_value=NEW):
            page = self.client.get(reverse("accounts:node-detail", args=[self.node.pk]))
        self.assertContains(page, "não confere com o publicado")
        self.assertContains(page, "Versão v0.17.0 disponível")

    def test_it_waits_for_the_work_in_progress(self):
        self.order()
        from apps.accounts.models import Account
        account = Account.objects.create(node=self.node, organization=self.org, label="A", email="a@example.com", password_enc="x")
        job = Job.objects.create(account=account, node=self.node, action_code=1, status="running", inputs_json="{}")
        self.assertIsNone(self.ask().json()["update"])
        Job.objects.filter(pk=job.pk).update(status="finished")
        self.assertEqual(self.ask().json()["update"]["version"], "0.17.0")

    def test_another_node_neither_sees_nor_closes_it(self):
        self.order()
        other = Node.objects.create(name="outro", organization=self.org, transport="https", agent_image="windows-exe")
        head = {"HTTP_X_AGENT_TOKEN": other.new_agent_token, "HTTP_X_AGENT_NODE_ID": str(other.pk)}
        self.assertIsNone(self.ask(**head).json()["update"])
        update = AgentUpdateRequest._base_manager.get()
        AgentUpdateRequest._base_manager.update(status="running")
        self.assertFalse(self.client.post(ASK, {"id": str(update.pk), "status": "failed"}, content_type="application/json", **head).json()["ok"])
        self.assertIn(self.ask(HTTP_X_AGENT_TOKEN="errado", HTTP_X_AGENT_NODE_ID=str(other.pk)).status_code, (401, 403))

    def test_a_reader_or_a_switched_off_computer_cannot_ask(self):
        Node.objects.filter(pk=self.node.pk).update(updater_last_seen_at=None)
        self.order()
        Node.objects.filter(pk=self.node.pk).update(updater_last_seen_at=timezone.now())
        Membership.objects.filter(user=self.owner).update(role="viewer")
        self.assertIn(self.order().status_code, (403, 404))
        self.assertFalse(AgentUpdateRequest._base_manager.exists())

    def test_the_docker_update_never_takes_a_windows_node(self):
        from apps.notes.services import RegistryRelease
        host = DockerHost.objects.create(name="h", organization=self.org, last_seen_at=timezone.now())
        self.node.docker_host = host
        docker = RegistryRelease("agent", "r", "0.17.0", digest="sha256:" + "a" * 64)
        self.assertFalse(rollout.eligible(self.node, docker))
        self.node.agent_image = "r"
        self.assertTrue(rollout.eligible(self.node, docker))
