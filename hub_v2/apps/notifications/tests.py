"""N-235: notices per person -- who gets them, repeats adding up, preferences, reading, the pages."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from apps.accounts.models import Account, GameAccount, Node
from apps.audit.models import AuditEvent
from apps.orgs.models import Membership
from apps.orgs.services import default_organization

from . import catalog, services
from .models import Notification, NotificationPreference
from .signals import device_of

WIN_CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
ANDROID_FF = "Mozilla/5.0 (Android 14; Mobile; rv:130.0) Gecko/130.0 Firefox/130.0"


class Base(TestCase):
    def setUp(self):
        User = get_user_model()
        self.org = default_organization()
        self.user = User.objects.create_user("n235", "n235@example.com", "x")
        self.other = User.objects.create_user("n235b", "n235b@example.com", "x")
        self.stranger = User.objects.create_user("n235c", "n235c@example.com", "x")
        for user in (self.user, self.other):
            Membership.objects.update_or_create(organization=self.org, user=user, defaults={"role": Membership.OWNER})
        Membership.objects.filter(user=self.stranger).delete()      # someone of another organization
        node = Node.objects.create(name="node-235")
        self.account = Account.objects.create(node=node, label="lobby", email="l@example.com", password_enc="enc")
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, server_id="s1-br",
                                             server_language="br", server_number=1, name="Greed")


class DeliveryTests(Base):
    def test_a_game_event_reaches_every_member_of_the_organization(self):
        services.from_game_event("attack_alert", game_account=self.ga, title="Ataque chegando", body="Polis\nmais")
        got = Notification.objects.filter(kind="attack_alert")
        self.assertEqual(sorted(got.values_list("user__username", flat=True)), ["n235", "n235b"])
        notice = got.get(user=self.user)
        self.assertEqual((notice.category, notice.url, notice.tone), ("jogo", "/game/", "bad"))
        self.assertIn("Greed", notice.body)

    def test_the_same_event_again_while_unread_adds_up(self):
        for _ in range(3):
            services.from_game_event("raid_alert", game_account=self.ga, title="Piratas")
        notice = Notification.objects.get(user=self.user, kind="raid_alert")
        self.assertEqual(notice.count, 3)
        notice.read_at = notice.created_at
        notice.save()
        services.from_game_event("raid_alert", game_account=self.ga, title="Piratas")
        self.assertEqual(Notification.objects.filter(user=self.user, kind="raid_alert").count(), 2)

    def test_a_source_becomes_one_notice_only(self):
        for _ in range(2):
            services.deliver([self.user], kind="incident", title="Lentidão", source_key="incident:1")
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)

    def test_turned_off_in_the_bell_keeps_nothing(self):
        NotificationPreference.objects.create(user=self.user, data={"attack_alert": {"bell": False, "email": False}})
        services.from_game_event("attack_alert", game_account=self.ga, title="Ataque")
        self.assertFalse(Notification.objects.filter(user=self.user).exists())
        self.assertTrue(Notification.objects.filter(user=self.other).exists())

    def test_locked_kinds_cannot_be_turned_off(self):
        data = {"login": {"bell": False, "email": False}}
        self.assertTrue(catalog.wants(data, "login", "bell"))
        self.assertTrue(catalog.wants(data, "login", "email"))

    @override_settings(EMAIL_READY=True)
    def test_email_goes_only_to_who_wants_it(self):
        with mock.patch("apps.notifications.services._email_later") as email:
            services.deliver([self.user], kind="ticket", title="Resposta")      # e-mail on by default
            services.deliver([self.user], kind="attack_alert", title="Ataque")  # off by default
        self.assertEqual(email.call_count, 1)

    def test_each_game_event_has_its_own_name_and_an_unknown_one_stays_out(self):
        NotificationPreference.objects.create(user=self.user, data={"job_done": {"bell": True}})
        services.from_game_event("job_done", game_account=self.ga, title="Concluído: Login Diário")
        self.assertEqual(Notification.objects.get(user=self.user).kind, "job_done")
        services.from_game_event("something_new", game_account=self.ga, title="Algo novo")
        self.assertEqual(Notification.objects.filter(user=self.user).count(), 1)

    def test_the_telegram_dispatcher_feeds_the_bell_and_a_resend_does_not(self):
        from apps.telegram.services.notifications import notify

        notify(event_key="attack_alert", game_account=self.ga, account=self.account, title="Ataque", body="x")
        notify(event_key="attack_alert", game_account=self.ga, account=self.account, title="Ataque", body="x", bell=False)
        self.assertEqual(Notification.objects.get(user=self.user, kind="attack_alert").count, 1)


class SecurityTests(Base):
    def login(self, ua):
        return AuditEvent.objects.create(actor=self.user, actor_label="n235", action="login", category="acesso",
                                         user_agent=ua)

    def test_device_of_names_system_and_browser(self):
        self.assertEqual(device_of(WIN_CHROME), "Windows · Chrome")
        self.assertEqual(device_of(ANDROID_FF), "Android · Firefox")

    def test_only_a_new_device_warns(self):
        self.login(WIN_CHROME)                       # first ever
        self.login(WIN_CHROME)                       # same device
        self.assertFalse(Notification.objects.filter(kind="login").exists())
        self.login(ANDROID_FF)
        notice = Notification.objects.get(kind="login")
        self.assertEqual(notice.user, self.user)
        self.assertIn("Android · Firefox", notice.body)

    def test_password_change_warns_the_person(self):
        AuditEvent.objects.create(actor=self.user, action="user.password", category="usuarios")
        self.assertEqual(Notification.objects.get(user=self.user).kind, "account_change")
        self.assertFalse(Notification.objects.filter(user=self.other).exists())


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        services.from_game_event("attack_alert", game_account=self.ga, title="Ataque chegando")
        self.notice = Notification.objects.get(user=self.user)

    def test_the_topbar_shows_no_template_comment(self):
        page = self.client.get("/avisos/").content.decode()
        self.assertNotIn("#}", page)                  # a {# #} comment over two lines is printed as text
        self.assertNotIn("endcomment", page)
        self.assertIn('id="ik-bell-list"', page)

    def test_count_and_bell(self):
        self.assertContains(self.client.get("/avisos/contador/"), "ik-bell-dot")
        response = self.client.get("/avisos/sino/")
        self.assertContains(response, "Ataque chegando")
        self.assertContains(response, "Marcar tudo como lido")

    def test_opening_reads_and_goes_to_the_subject(self):
        response = self.client.get(f"/avisos/{self.notice.pk}/abrir/")
        self.assertRedirects(response, "/game/", fetch_redirect_response=False)
        self.notice.refresh_from_db()
        self.assertIsNotNone(self.notice.read_at)

    def test_someone_else_cannot_open_or_archive_it(self):
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(f"/avisos/{self.notice.pk}/abrir/").status_code, 404)
        self.assertEqual(self.client.post(f"/avisos/{self.notice.pk}/arquivar/").status_code, 404)

    def test_mark_all_read_from_the_bell(self):
        response = self.client.post("/avisos/lidos/", {"from": "bell", "state": "unread"})
        self.assertContains(response, "Tudo lido")
        self.assertEqual(services.unread_count(self.user, self.org), 0)

    def test_center_filters_and_archive(self):
        self.assertContains(self.client.get("/avisos/?state=unread&cat=jogo"), "Ataque chegando")
        self.assertNotContains(self.client.get("/avisos/?state=unread&cat=plano"), "Ataque chegando")
        self.client.post(f"/avisos/{self.notice.pk}/arquivar/", {"next": "/avisos/"})
        self.assertNotContains(self.client.get("/avisos/?state=all"), "Ataque chegando")
        self.assertContains(self.client.get("/avisos/?state=archived"), "Ataque chegando")

    def test_unsafe_next_stays_on_the_hub(self):
        response = self.client.post(f"/avisos/{self.notice.pk}/lido/", {"next": "https://example.org/"})
        self.assertRedirects(response, "/avisos/", fetch_redirect_response=False)

    def test_preferences_save(self):
        page = self.client.get("/avisos/preferencias/")
        self.assertContains(page, "Onde cada aviso chega")
        self.assertContains(page, "Bárbaros: reforço")
        self.assertNotContains(page, "Aviso do jogo")
        self.assertNotContains(page, "Outros do jogo")
        self.client.post("/avisos/preferencias/", {"attack_alert:email": "on"})
        data = NotificationPreference.objects.get(user=self.user).data
        self.assertEqual(data["attack_alert"], {"bell": False, "email": True})
        self.assertNotIn("login", data)


class DestinationTests(Base):
    """N-364: every notice opens something."""

    def test_island_and_combat_open_the_thing_itself(self):
        NotificationPreference.objects.create(user=self.user, data={"island_monitor": {"bell": True},
                                                                    "combat_report": {"bell": True}})
        services.from_game_event("island_monitor", game_account=self.ga, title="Mudança na ilha [84:92]", body="x")
        services.from_game_event("combat_report", game_account=self.ga, title="Combate — final", report_id="abc")
        urls = dict(Notification.objects.filter(user=self.user).values_list("kind", "url"))
        self.assertRegex(urls["island_monitor"], rf"^/intel/map/\?changes=84:92&world={self.ga.server_id}&since=\d+$")
        self.assertEqual(urls["combat_report"], "/combat/abc/")

    def test_a_kind_without_address_goes_to_its_page(self):
        services.from_game_event("proxy_change", account=self.account, title="Proxies: verificação automática")
        notice = Notification.objects.get(user=self.user, kind="proxy_change")
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"/avisos/{notice.pk}/abrir/")["Location"], "/organizacao/proxies/")

    def test_a_page_the_person_cannot_see_is_never_the_destination(self):
        from apps.access_control.policy import allowed

        n = Notification.objects.create(user=self.user, organization=self.org, category="servico", kind="captcha",
                                        title="Captcha pendente", url="")
        self.client.force_login(self.user)
        location = self.client.get(f"/avisos/{n.pk}/abrir/")["Location"]
        if not allowed(self.user, "platform.integrations.view", self.org):
            self.assertEqual(location, f"/avisos/{n.pk}/")

    def test_an_old_notice_without_address_still_opens_its_page(self):
        n = Notification.objects.create(user=self.user, organization=self.org, category="jogo", kind="island_monitor",
                                        title="Mudança na ilha", url="")
        self.client.force_login(self.user)
        response = self.client.get(f"/avisos/{n.pk}/abrir/")
        self.assertEqual(response["Location"], "/intel/islands/")
        n.refresh_from_db()
        self.assertIsNotNone(n.read_at)

    def _opens(self, notice):
        self.client.force_login(self.user)
        return self.client.get(f"/avisos/{notice.pk}/abrir/")["Location"]

    def _job(self, status="scheduled", action_code=17, game_account=None):
        from apps.jobs.models import Job

        return Job.objects.create(account=self.account, game_account=game_account or self.ga, node=self.account.node,
                                  action_code=action_code, status=status, inputs_json="{}", timeout_sec=60)

    def _notice(self, kind, url, body=""):
        return Notification.objects.create(user=self.user, organization=self.org, category="jogo", kind=kind, title="Aviso", body=body, url=url)

    def test_the_piracy_cycle_opens_the_job_of_the_account(self):
        """N-447: these notices opened the Pirataria page, which is switched off: a 404."""
        first = self._job()
        services.from_game_event("piracy_cycle", game_account=self.ga, account=self.account, title="Colônia fundada", body="[85:58]")
        told = Notification.objects.get(user=self.user, kind="piracy_cycle")
        self.assertEqual(told.url, f"/jobs/{first.pk}/")
        self.assertEqual(self._opens(told), f"/jobs/{first.pk}/")
        self.assertEqual(self.client.get(f"/jobs/{first.pk}/").status_code, 200)
        first.status = "success"
        first.save()
        self.assertEqual(self._opens(told), f"/jobs/{first.pk}/")                   # stopped: the last one it had
        now = self._job()
        other = GameAccount.objects.create(account=self.account, lobby_account_id=2, server_id="s1-br", server_language="br",
                                           server_number=1, name="Outra")
        self._job(game_account=other)
        self.assertEqual(self._opens(told), f"/jobs/{now.pk}/")
        old = self._notice("piracy_cycle", "/pirataria/", "Greed · [85:58]")
        self.assertEqual(self._opens(old), f"/jobs/{now.pk}/")
        lost = self._notice("piracy_cycle", "/pirataria/", "Sumida")
        self.assertEqual(self._opens(lost), f"/avisos/{lost.pk}/")

    def test_a_job_the_cleanup_took_shows_the_notice(self):
        job = self._job(status="failed", action_code=1)
        kept, gone = self._notice("job_failed", f"/jobs/{job.pk}/"), self._notice("job_failed", "/jobs/11111111-2222-3333-4444-555555555555/")
        self.assertEqual(self._opens(kept), f"/jobs/{job.pk}/")
        self.assertEqual(self._opens(gone), f"/avisos/{gone.pk}/")
        self.assertEqual(self.client.get(f"/avisos/{gone.pk}/").status_code, 200)
        self.assertEqual(self._opens(self._notice("job_failed", "/jobs/")), "/jobs/")

    def test_a_notice_with_nowhere_to_go_opens_itself(self):
        n = Notification.objects.create(user=self.user, organization=self.org, category="jogo", kind="game_other",
                                        title="Algo aconteceu", body="O texto inteiro do aviso.", url="")
        self.client.force_login(self.user)
        response = self.client.get(f"/avisos/{n.pk}/abrir/")
        self.assertEqual(response["Location"], f"/avisos/{n.pk}/")
        page = self.client.get(response["Location"]).content.decode()
        self.assertIn("O texto inteiro do aviso.", page)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/avisos/{n.pk}/").status_code, 404)    # only its owner sees it

    def test_back_always_fetches_the_page_again(self):
        self.client.force_login(self.user)
        page = self.client.get("/avisos/").content.decode()
        self.assertIn('"historyCacheSize": 0', page)


class ReleaseTests(Base):
    """N-366: a new version reaches everybody, also people of other organizations."""

    def test_the_release_is_published_and_told_to_everybody(self):
        from apps.notes.models import ChangeLogEntry

        entry, sent = services.announce_release(title="Avisos sempre levam ao lugar certo",
                                                body="Cada aviso abre o que ele conta.\nDetalhe.", version="0.28.47")
        self.assertEqual((entry.visibility, entry.published_version), ("published", "0.28.47"))
        owners = set(Notification.objects.filter(kind="update").values_list("user__username", flat=True))
        self.assertTrue({"n235", "n235b", "n235c"} <= owners)
        notice = Notification.objects.get(user=self.stranger, kind="update")
        self.assertEqual(notice.url, f"/avisos/novidades/#r{entry.pk}")
        self.assertEqual(notice.body, "Cada aviso abre o que ele conta.")
        services.announce_release(title="Outra", body="b", version="0.28.48")
        self.assertEqual(ChangeLogEntry.objects.filter(visibility="published").count(), 2)

    def test_the_bold_of_the_text_is_shown_as_bold(self):
        entry, _sent = services.announce_release(title="Com destaque", version="0.60.0",
                                                 body="- **Motivo:** escreva <b>aqui</b>.\n- Sem destaque, 2 * 3.")
        notice = Notification.objects.get(user=self.stranger, kind="update")
        self.assertEqual(notice.body, "Motivo: escreva <b>aqui</b>.")
        Notification.objects.filter(pk=notice.pk).update(body="- **Antigo:** já gravado")
        self.client.force_login(self.stranger)
        page = self.client.get("/avisos/novidades/").content.decode()
        self.assertIn("<span><strong>Motivo:</strong> escreva &lt;b&gt;aqui&lt;/b&gt;.</span>", page)
        self.assertIn("<span>Sem destaque, 2 * 3.</span>", page)
        for url in ("/avisos/", f"/avisos/{notice.pk}/"):
            page = self.client.get(url).content.decode()
            self.assertNotIn("**", page.split("</head>")[-1].split("<script")[0] if url == "/avisos/" else page.split('nd-body">')[1].split("</div>")[0])

    def test_the_novidades_page_shows_only_what_was_published(self):
        from apps.notes.services import record_change

        record_change(title="interno com detalhe", body="x", visibility="dev")
        services.announce_release(title="Para todos", body="texto claro", version="0.6.35", component="agent")
        self.client.force_login(self.stranger)
        page = self.client.get("/avisos/novidades/").content.decode()
        self.assertIn("Para todos", page)
        self.assertIn("v0.6.35", page)
        self.assertNotIn("interno com detalhe", page)


class WhereMyAccountsAreTests(Base):
    """Novidades marks the agent version each of the user's agents runs (Rodrigo, 19/12)."""

    def _publish(self):
        for version in ("0.6.35", "0.6.36", "0.6.37"):
            services.announce_release(title=f"Agente {version}", body="x", version=version, component="agent")

    def test_the_card_of_the_running_version_is_marked_with_the_agent_and_accounts(self):
        self._publish()
        Node.objects.filter(pk=self.account.node_id).update(agent_version="0.6.36")
        self.client.force_login(self.user)
        page = self.client.get("/avisos/novidades/").content.decode()
        self.assertEqual(page.count("Suas contas estão aqui"), 1)
        self.assertIn("node-235", page)
        self.assertIn("Greed", page)
        self.assertIn("atualização pendente", page)                       # 0.6.37 is out, this agent is on 0.6.36

    def test_a_version_without_a_note_marks_the_last_one_before_it(self):
        from .views import _my_agents
        from apps.notes.models import ChangeLogEntry

        self._publish()
        Node.objects.filter(pk=self.account.node_id).update(agent_version="0.6.38")
        entries = list(ChangeLogEntry.objects.filter(visibility="published", component="agent"))
        mine = _my_agents(entries, "0.6.37")
        marked = [e.published_version for e in entries if getattr(e, "here", None)]
        self.assertEqual((marked, mine[0]["behind"]), (["0.6.37"], False))

    def test_someone_of_another_organization_sees_no_mark(self):
        self._publish()
        Node.objects.filter(pk=self.account.node_id).update(agent_version="0.6.37")
        self.client.force_login(self.stranger)
        self.assertNotIn("Suas contas estão aqui", self.client.get("/avisos/novidades/").content.decode())
