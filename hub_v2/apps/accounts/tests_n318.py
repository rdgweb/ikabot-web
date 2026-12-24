"""N-318: the platform admin working in someone's organization can ask for the platform's agent there (registering
the account already worked, the button gave 404); someone who can't ask doesn't see the card."""
from apps.accounts.models import Node
from apps.orgs.models import Membership
from apps.orgs.tests_system import Base, _user


class PlatformAgentRequestTests(Base):
    def setUp(self):
        super().setUp()
        self.node.accounts.all().delete()
        self.node.delete()

    def _work_in_org(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["active_organization"] = str(self.org.pk)
        session.save()

    def test_the_platform_admin_in_another_organization_gets_the_node(self):
        self._work_in_org(_user("rodrigo", is_staff=True, is_superuser=True))
        self.assertContains(self.client.get("/accounts/create/"), "Agente da plataforma")
        response = self.client.post("/accounts/nodes/plataforma/")
        node = Node._base_manager.get(organization=self.org)
        self.assertRedirects(response, f"/accounts/create/?node={node.pk}", fetch_redirect_response=False)

    def test_a_viewer_does_not_see_the_card_and_cannot_ask(self):
        viewer = _user("visitante")
        Membership.objects.create(organization=self.org, user=viewer, role=Membership.VIEWER)
        self._work_in_org(viewer)
        self.assertEqual(self.client.get("/accounts/create/").status_code, 403)      # can't register accounts either
        self.assertIn(self.client.post("/accounts/nodes/plataforma/").status_code, (403, 404))
        self.assertFalse(Node._base_manager.filter(organization=self.org).exists())

    def test_the_form_gets_the_node_without_reloading(self):
        # what was typed in the account form stays: the button asks for the node and gets it back as JSON
        self._work_in_org(self.tester)
        response = self.client.post("/accounts/nodes/plataforma/", HTTP_ACCEPT="application/json")
        node = Node._base_manager.get(organization=self.org)
        answer = response.json()
        self.assertEqual((answer["node"], answer["name"]), (str(node.pk), node.name))
        self.assertTrue(answer["until"])                                         # N-226: how long it is kept
        page = self.client.get("/accounts/create/").content.decode()
        self.assertIn("usePlatform()", page)
        self.assertNotIn('type="submit" form="ac-platform-node"', page)


class TokenPasteTests(Base):
    """N-318: the token pasted as it comes — only the value, the cookie, or the whole cookie line — keeps only the value."""

    VALUE = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"

    def test_every_way_of_pasting_keeps_only_the_value(self):
        from apps.accounts.forms import normalize_gf_token

        for pasted in (self.VALUE, f"gf-token-production={self.VALUE}", f"'gf-token-production={self.VALUE}'",
                       f"a=1; gf-token-production={self.VALUE}; b=2", f"  {self.VALUE}\n"):
            self.assertEqual(normalize_gf_token(pasted), self.VALUE, pasted)
        self.assertEqual(normalize_gf_token(""), "")

    def test_something_that_is_not_a_token_is_refused(self):
        from django import forms
        from apps.accounts.forms import normalize_gf_token

        for pasted in ("a=1; b=2", "curto", "dois pedacos de texto aqui"):
            with self.assertRaises(forms.ValidationError):
                normalize_gf_token(pasted)
