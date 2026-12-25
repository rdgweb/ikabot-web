"""N-122: what the terms promise is what the service does."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.orgs import services
from apps.orgs.models import TermsAcceptance
from apps.users.models import AccountProtection
from apps.website.models import InviteRequest


class TermsTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("pessoa", password="x")
        self.client.force_login(self.user)

    def accept(self, version):
        TermsAcceptance.objects.create(user=self.user, version=version)

    def test_nobody_is_stopped_while_the_version_is_the_same_or_was_never_asked(self):
        self.assertNotIn("/termos/aceitar/", self.client.get("/conta/").get("Location", ""))
        self.client.logout()
        self.client.force_login(self.user)
        self.accept(services.TERMS_VERSION)
        self.assertEqual(self.client.get("/conta/").status_code, 200)
        self.assertEqual(self.client.get("/termos/aceitar/").get("Location"), "/")

    def test_a_new_version_is_accepted_once_and_the_page_asked_for_opens(self):
        self.accept("versao-antiga")
        page = {"HTTP_SEC_FETCH_MODE": "navigate"}
        self.assertRedirects(self.client.get("/conta/?tab=privacy", **page), "/termos/aceitar/")
        boosted = self.client.get("/conta/", HTTP_HX_REQUEST="true")
        self.assertEqual((boosted.status_code, boosted["HX-Redirect"]), (204, "/termos/aceitar/"))
        self.assertEqual(self.client.get("/pt/termos/").status_code, 200)                 # it can be read first
        self.client.get("/conta/?tab=privacy", HTTP_ACCEPT="text/html,*/*")                 # an older browser
        self.assertContains(self.client.post("/termos/aceitar/"), "Marque o aceite")
        self.assertRedirects(self.client.post("/termos/aceitar/", {"accept_terms": "1"}), "/conta/?tab=privacy")
        self.assertEqual(set(self.user.terms_acceptances.values_list("version", flat=True)), {"versao-antiga", services.TERMS_VERSION})
        with patch.object(services, "TERMS_VERSION", "outra"):
            self.assertRedirects(self.client.get("/conta/"), "/termos/aceitar/")

    def test_what_the_browser_fetches_by_itself_is_not_the_page_to_go_back_to(self):
        self.accept("versao-antiga")
        self.client.get("/conta/?tab=privacy", HTTP_SEC_FETCH_MODE="navigate")
        for path, dest in (("/sw.js", "serviceworker"), ("/manifest.webmanifest", "manifest")):
            answer = self.client.get(path, HTTP_SEC_FETCH_MODE="same-origin", HTTP_SEC_FETCH_DEST=dest)
            self.assertEqual(answer.status_code, 200)                                      # the app's files always answer
        self.client.get("/settings/tour/state/", HTTP_SEC_FETCH_MODE="cors", HTTP_ACCEPT="*/*")
        self.assertRedirects(self.client.post("/termos/aceitar/", {"accept_terms": "1"}), "/conta/?tab=privacy")

    def test_who_was_already_waiting_with_the_wrong_page_goes_to_the_start(self):
        self.accept("versao-antiga")
        session = self.client.session
        session["terms_next"] = "/sw.js"
        session.save()
        self.assertRedirects(self.client.post("/termos/aceitar/", {"accept_terms": "1"}), "/", fetch_redirect_response=False)

    def test_the_file_of_the_app_opened_as_a_page_goes_to_the_hub(self):
        self.assertRedirects(self.client.get("/sw.js", HTTP_SEC_FETCH_MODE="navigate"), "/", fetch_redirect_response=False)

    def test_leaving_keeps_only_the_proof_of_the_acceptance(self):
        from apps.settings_app.management.commands.service_cycle import cleanup

        self.accept(services.TERMS_VERSION)
        AccountProtection.objects.create(user=self.user, erase_after=timezone.now() - timedelta(minutes=1))
        with patch("apps.users.privacy.blocked", return_value=""), self.captureOnCommitCallbacks(execute=True):
            cleanup()
        self.assertFalse(get_user_model().objects.filter(username="pessoa").exists())
        event = AuditEvent.objects.get(action="privacy.erased")
        self.assertEqual(event.details["termos"][0]["version"], services.TERMS_VERSION)

    def test_old_invitation_requests_go_without_waiting_for_a_new_one(self):
        from apps.settings_app.management.commands.service_cycle import cleanup

        for days in (400, 10):
            row = InviteRequest.objects.create(email=f"d{days}@example.com")
            InviteRequest.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=days))
        cleanup()
        self.assertEqual(list(InviteRequest.objects.values_list("email", flat=True)), ["d10@example.com"])
