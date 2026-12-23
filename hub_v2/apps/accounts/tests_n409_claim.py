"""N-409: a lobby registered again goes to who confirms it by the lobby's own e-mail -- never by the one typed, never
without the other registration's reading saying the same -- and the lobby's data shows in the account."""
import re

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings

from apps.accounts.models import Account, AccountClaim, GameAccount, Node
from apps.accounts.services.discover_service import sync_game_accounts
from apps.notifications.models import Notification
from apps.orgs.models import Membership, Organization

MAIL = {"EMAIL_READY": True, "EMAIL_BACKEND": "django.core.mail.backends.locmem.EmailBackend", "SITE_URL": "https://site.example"}
LOBBY = [{"lobby_account_id": n, "server_id": f"s{s}-br", "server_language": "br", "server_number": s, "name": name}
         for n, s, name in ((5, 78, "Heitor"), (6, 81, "Pandora"))]


@override_settings(**MAIL)
class ClaimTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", "admin@example.com", "x")
        self.first, self.second = self.account("Norte"), self.account("Sul")
        for account in (self.first, self.second):
            self.lobby(account)
            sync_game_accounts(str(account.pk), LOBBY)
        self.enter("sul")

    def account(self, name):
        org = Organization.objects.create(name=name, slug=name.lower())
        user = get_user_model()(username=name.lower(), email=f"dono-{name.lower()}@example.com")
        user._own_organization = True
        user.save()
        Membership.objects.create(organization=org, user=user, role=Membership.OWNER)
        node = Node.objects.create(name=name, organization=org, transport="https")
        return Account.objects.create(node=node, label=f"Conta {name}", email=f"digitado-{name}@example.com", password_enc="x",
                                      organization=org)

    def lobby(self, account, email="joao@example.com", validated=True, gameforge_id="gf-1"):
        Account._base_manager.filter(pk=account.pk).update(lobby_email=email, lobby_email_validated=validated, lobby_user_id=gameforge_id)

    def enter(self, username):
        self.client.force_login(get_user_model().objects.get(username=username))

    def ask(self):
        return self.client.post("/organizacao/subcontas/", {"claim_account": str(self.second.pk)}, follow=True).content.decode()

    def link(self):
        return re.search(r"https://site\.example(/confirmar-conta/\S+/)", mail.outbox[-1].body)[1]

    def active(self, account):
        return {ga.active for ga in GameAccount._base_manager.filter(account=account)}

    def test_the_owner_confirms_and_the_lobby_changes_registration(self):
        self.assertIn("Confirmar por e-mail", self.client.get("/organizacao/subcontas/").content.decode())
        page = self.ask()
        self.assertIn("Sem acesso a esse e-mail?", page)
        self.assertEqual([m.to for m in mail.outbox], [["joao@example.com"]])
        self.assertNotIn("joao@example.com", page)
        self.assertNotIn("Norte", page + mail.outbox[0].body)
        self.client.logout()
        link = self.link()
        self.assertEqual(self.client.get(link).status_code, 200)
        self.assertEqual(self.client.get(link)["Referrer-Policy"], "same-origin")
        self.assertEqual((self.active(self.first), self.active(self.second)), ({True}, {False}))       # opening changes nothing
        self.assertContains(self.client.post(link), "Conta confirmada")
        self.assertEqual((self.active(self.first), self.active(self.second)), ({False}, {True}))
        self.assertEqual(self.client.post(link).status_code, 410)
        moved = {n.user.username: n for n in Notification.objects.filter(kind="account_moved")}
        self.assertEqual(set(moved), {"norte", "sul"})
        self.assertNotIn("Sul", moved["norte"].title + moved["norte"].body)
        self.assertTrue(Notification.objects.filter(user=self.admin, title__startswith="Conta mudou").exists())
        sync_game_accounts(str(self.first.pk), LOBBY)                    # the old one does not take it back by itself
        self.assertEqual((self.active(self.first), self.active(self.second)), ({False}, {True}))

    def test_the_link_works_for_whoever_is_logged_in_the_old_registration(self):
        self.ask()
        self.enter("norte")
        self.assertContains(self.client.get(self.link()), "Heitor")
        self.assertContains(self.client.post(self.link()), "Conta confirmada")
        self.assertEqual((self.active(self.first), self.active(self.second)), ({False}, {True}))
        self.assertEqual(set(Notification._base_manager.filter(kind="account_moved").values_list("user__username", flat=True)), {"norte", "sul"})

    def test_only_when_both_readings_agree_and_the_email_is_validated(self):
        for other in ({"email": "pedro@example.com"}, {"gameforge_id": "gf-2"}, {"validated": False}, {"gameforge_id": ""}):
            self.lobby(self.second, **other)
            page = self.ask()
            self.assertIn("Fale com o suporte", page)
            self.assertNotIn("Confirmar por e-mail", page)
        self.assertEqual((mail.outbox, AccountClaim.objects.count()), ([], 0))

    def test_an_account_nobody_else_has_asks_for_nothing(self):
        Account._base_manager.filter(pk=self.first.pk).update(active=False)
        self.ask()
        self.assertEqual(mail.outbox, [])
        self.enter("norte")
        self.client.post("/organizacao/subcontas/", {"claim_account": str(self.second.pk)})      # another organization's
        self.assertEqual(mail.outbox, [])

    def test_the_sending_is_limited(self):
        self.ask()
        self.assertIn("Aguarde alguns minutos", self.ask())
        self.assertEqual(len(mail.outbox), 1)
        old = self.link()
        for _ in range(3):
            AccountClaim.objects.update(created_at="2026-12-01T00:00:00Z") if _ == 0 else None
            self.ask()
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.client.get(old).status_code, 410)          # only the last link works

    def test_a_link_dies_when_the_lobby_is_no_longer_with_the_same_one(self):
        self.ask()
        Account._base_manager.filter(pk=self.first.pk).update(active=False)
        self.assertEqual(self.client.post(self.link()).status_code, 410)
        self.assertEqual(self.active(self.second), {False})


class LobbyUserTests(ClaimTests):
    """The agent tells the lobby's data of its own accounts; the account page shows them."""

    def tell(self, account, node, **data):
        return self.client.post(f"/api/agent/accounts/{account.pk}/lobby-user/", data, content_type="application/json",
                                HTTP_X_AGENT_TOKEN=node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(node.pk))

    def test_only_the_agent_of_the_account_tells_it(self):
        node, other = (Node.objects.create(name=n, organization=self.second.organization, transport="https") for n in ("meu", "alheio"))
        Account._base_manager.filter(pk=self.second.pk).update(node=node)
        data = {"email": "novo@example.com", "validated": True, "gameforge_id": "gf-9"}
        self.assertEqual(self.tell(self.second, other, **data).status_code, 404)
        self.assertEqual(self.tell(self.second, node, **data).status_code, 200)
        self.assertEqual(self.tell(self.second, node, email="").status_code, 400)
        page = self.client.get(f"/accounts/{self.second.pk}/").content.decode()
        for text in ("novo@example.com", "gf-9", "Validado", "Diferente do cadastro"):
            self.assertIn(text, page)


# the shared setup runs its own tests only once
for _name in [n for n in dir(ClaimTests) if n.startswith("test_")]:
    setattr(LobbyUserTests, _name, None)
