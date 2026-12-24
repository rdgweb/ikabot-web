"""N-318: a new account proves its login right away, with or without a token, and its page tells each step, why it
stopped and what to do — never trying the same refused login twice."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.accounts.services import first_login
from apps.jobs.models import Job, JobLog
from apps.orgs.models import Membership, Organization
from apps.orgs.tests_system import Base, _user
from core.encryption import decrypt

TOKEN = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
FAILED = "Falha na autenticação do lobby: "


class FirstLoginTests(Base):
    def setUp(self):
        super().setUp()
        Node._base_manager.filter(pk=self.node.pk).update(agent_last_seen_at=timezone.now(), proxy="http://u:segredo@10.9.8.7:80")
        self.node.refresh_from_db()
        self.client.force_login(self.tester)
        session = self.client.session
        session["active_organization"] = str(self.org.pk)
        session.save()
        self.url = reverse("accounts:account-first-login", args=[self.account.pk])
        self.page = reverse("accounts:account-detail", args=[self.account.pk])

    def job(self, status, *logs, ago=0, **extra):
        job = Job._base_manager.create(account=self.account, node=self.node, action_code=101, status=status,
                                       finished_at=timezone.now() - timedelta(hours=ago) if status in ("finished", "error") else None, **extra)
        for level, message in logs:
            JobLog._base_manager.create(job=job, level=level, message=message)
        return job

    def jobs(self, account=None):
        return Job._base_manager.filter(account=account or self.account, action_code=101)

    def panel(self):
        return first_login.panel(Account._base_manager.select_related("node").get(pk=self.account.pk))

    # ── the login is asked for ──
    def test_a_new_account_asks_for_the_login_with_or_without_a_token(self):
        for label, token in (("Sem token", ""), ("Com token", TOKEN)):
            answer = self.client.post(reverse("accounts:account-create"), {
                "node": self.node.pk, "label": label, "email": "n@example.com", "password": "s3nha", "gf_token": token, "notes": ""})
            account = Account._base_manager.get(label=label)
            self.assertRedirects(answer, reverse("accounts:account-detail", args=[account.pk]))
            self.assertEqual(self.jobs(account).count(), 1)

    def test_the_platforms_agent_also_proves_the_login_and_shows_it_coming_up(self):
        waiting = Node._base_manager.create(name="Agente da plataforma", organization=self.org, transport="https", platform_managed=True)
        answer = self.client.post(reverse("accounts:account-create"), {
            "node": waiting.pk, "label": "Plataforma", "email": "p@example.com", "password": "s3nha", "gf_token": "", "notes": ""})
        account = Account._base_manager.get(label="Plataforma")
        self.assertEqual(self.jobs(account).count(), 1)
        page = self.client.get(answer.url)
        self.assertContains(page, "Subindo")
        self.assertContains(page, "O login começa quando o agente conectar")
        self.assertContains(page, "Proxy da conta")

    def test_editing_only_proves_again_when_the_login_changed(self):
        base = {"node": self.node.pk, "label": "Conta T", "email": "t@example.com", "active": "on", "password": "", "gf_token": "", "notes": ""}
        edit = reverse("accounts:account-edit", args=[self.account.pk])
        self.client.post(edit, {**base, "label": "Outro nome"})
        self.assertEqual(self.jobs().count(), 0)
        self.client.post(edit, {**base, "password": "nova"})
        self.client.post(edit, {**base, "password": "nova2"})                # one at a time
        self.assertEqual(self.jobs().count(), 1)

    # ── what the page tells ──
    def test_each_refusal_has_its_reason_and_next_step(self):
        cases = {
            "Login rejeitado — credenciais inválidas ou conta bloqueada": ("credentials", "required"),
            "Conflito no login: status=409 (error=Invalid credentials) — x": ("credentials", "required"),
            "Conflito no login: status=409 (errorTypes=CREDENTIALS_INVALID,SERVICE_ERROR) — Gameforge recusou o login; IP bloqueado": ("refused", "required"),
            "Conflito no login: status=409 (type=SESSION_CONFLICT) — x": ("conflict", "optional"),
            "2FA necessário — não suportado ainda pelo agent": ("otp", "token"),
            "Captcha necessário no lobby — tente novamente mais tarde": ("challenge", "token"),
            "Falha ao conectar ao lobby: ProxyError(Tunnel connection failed)": ("route", ""),
            "Agente da plataforma sem proxy: conexao com o jogo bloqueada": ("no_proxy", ""),
            "ikabotapi retornou um blackbox vazio": ("ours", ""),
            "Login falhou com status 500 (resposta sem token)": ("unknown", "optional"),
        }
        for text, (code, retry) in cases.items():
            self.job("error", ("error", FAILED + text))
            state = self.panel()
            self.assertEqual((state["code"], state["retry"], state["state"], state["can_retry"]), (code, retry, "bad", True), text)
            page = self.client.get(self.page)
            self.assertContains(page, first_login.PROBLEMS[code][0])
            self.assertNotContains(page, "10.9.8.7")
            self.assertNotContains(page, "segredo")

    def test_the_steps_follow_the_job(self):
        self.job("queued")
        self.assertEqual([s["state"] for s in self.panel()["steps"]], ["ok", "ok", "wait", "wait"])
        self.assertTrue(self.panel()["pending"])
        self.assertContains(self.client.get(self.page), "every 5s")
        self.jobs().delete()
        self.job("running", ("info", "Autenticação no lobby bem-sucedida (com e-mail e senha)"))
        steps = self.panel()["steps"]
        self.assertEqual((steps[2]["text"], steps[3]["text"]), ("Com e-mail e senha", "Buscando"))
        self.jobs().delete()
        Node._base_manager.filter(pk=self.node.pk).update(agent_last_seen_at=timezone.now() - timedelta(hours=1))
        self.job("queued")
        self.assertEqual(self.panel()["steps"][0]["text"], "Fora do ar")

    def test_ready_with_its_characters_then_leaves_the_page(self):
        GameAccount._base_manager.create(account=self.account, lobby_account_id=1, name="Argo", server_id="s7-br",
                                         server_number=7, server_language="br")
        good = [("info", "Autenticação no lobby bem-sucedida (pelo token)"), ("info", "DISCOVER_RESULT:" + json.dumps([]))]
        with patch("apps.accounts.services.discover_service.sync_game_accounts"):
            job = self.job("finished", *good)
        state = self.panel()
        self.assertEqual((state["state"], state["steps"][2]["text"], state["steps"][3]["text"], state["can_retry"]),
                         ("ok", "Pelo token", "1 encontrado", False))
        Job._base_manager.filter(pk=job.pk).update(finished_at=timezone.now() - timedelta(minutes=6))
        self.assertIsNone(self.panel())
        self.assertNotContains(self.client.get(self.page), 'id="first-login"')

    def test_no_character_and_another_registration(self):
        done = [("info", "Autenticação no lobby bem-sucedida"), ("info", "DISCOVER_RESULT:[]")]
        self.job("finished", *done)
        self.assertIn("não tem personagem", self.panel()["title"])
        GameAccount._base_manager.create(account=self.account, lobby_account_id=1, server_id="s7-br", server_number=7,
                                         server_language="br", active=False, in_use_elsewhere=True)
        state = self.panel()
        self.assertIn("outro cadastro", state["title"])
        self.assertFalse(state["can_retry"])

    # ── trying again ──
    def test_a_refused_password_needs_something_new(self):
        self.job("error", ("error", FAILED + "Login rejeitado — credenciais inválidas"))
        self.assertContains(self.client.post(self.url), "pode travar a conta")
        self.assertEqual(self.jobs().count(), 1)
        answer = self.client.post(self.url, {"gf_token": f"gf-token-production={TOKEN}"})
        self.assertContains(answer, "Na fila do agente")
        self.assertNotContains(answer, TOKEN)
        self.account.refresh_from_db()
        self.assertEqual(decrypt(self.account.gf_token_enc), TOKEN)
        self.assertEqual(self.jobs().count(), 2)
        self.client.post(self.url, {"password": "outra"})                     # already going: nothing changes
        self.assertEqual(self.jobs().count(), 2)
        self.account.refresh_from_db()
        self.assertEqual(self.account.password_enc, "x")

    def test_a_bad_token_is_told_and_a_dead_route_just_tries_again(self):
        self.job("error", ("error", FAILED + "2FA necessário"))
        self.assertContains(self.client.post(self.url, {"password": "x"}), "Cole o token")
        self.assertContains(self.client.post(self.url, {"gf_token": "a=1; b=2"}), "form-error")
        self.assertEqual(self.jobs().count(), 1)
        self.jobs().delete()
        self.job("error", ("error", FAILED + "Falha ao conectar ao lobby: timed out"))
        self.client.post(self.url)
        self.assertEqual(self.jobs().count(), 2)

    def test_when_it_ends_the_page_comes_again(self):
        self.job("queued")
        self.assertNotIn("HX-Refresh", self.client.get(self.url).headers)
        self.jobs().delete()
        self.job("error", ("error", FAILED + "x"))
        self.assertEqual(self.client.get(self.url).headers["HX-Refresh"], "true")

    def test_a_character_waiting_says_until_when_and_why(self):
        GameAccount._base_manager.create(
            account=self.account, lobby_account_id=1, name="Argo", server_id="s7-br", server_number=7, server_language="br",
            login_blocked_until=timezone.now() + timedelta(minutes=20), login_block_kind="conflict",
            login_block_reason="Conflito no login: status=409 (errorTypes=CREDENTIALS_INVALID) — x")
        page = self.client.get(self.page)
        self.assertContains(page, "login às")
        self.assertContains(page, "GameForge recusou o login")
        self.assertNotContains(page, "outro lugar")

    # ── who may ──
    def test_others_cannot_see_or_ask(self):
        self.job("error", ("error", FAILED + "timed out"))
        viewer = _user("visitante")
        Membership.objects.create(organization=self.org, user=viewer, role=Membership.VIEWER)
        other = _user("vizinho")
        Membership.objects.create(organization=Organization.objects.create(name="Outra", slug="outra"), user=other, role="owner")
        for user, codes in ((viewer, (403,)), (other, (404,))):
            self.client.force_login(user)
            self.assertIn(self.client.post(self.url).status_code, codes)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.jobs().count(), 1)
