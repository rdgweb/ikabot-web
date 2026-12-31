"""N-450: the special cycle calls "Abandonar Colônia", and the captcha history says what the game really answered."""
import base64
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from apps.captcha.models import CaptchaChallenge
from apps.jobs.models import Job
from apps.piracy import leaving
from apps.piracy.models import PiracyColony
from apps.piracy.tests_n441_hunt import HuntBase

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x01" * 40).decode()


@override_settings(AGENT_TOKEN="test-agent-token", AGENT_ALLOWED_IPS="")
class LeavingTests(HuntBase):
    def setUp(self):
        super().setUp()
        self.sent = []
        for target in ("apps.jobs.signals.dispatch_job", "apps.telegram.services.notifications.notify"):
            fake = patch(target, side_effect=lambda *a, **k: True)
            fake.start()
            self.addCleanup(fake.stop)
        self.colony = PiracyColony._base_manager.create(game_account=self.ga, status="leaving", avatar_id="999", player_name="Vasco", island_id="1",
                                                        position=4, x=77, y=75, known_towns=["101"], town_id="555")

    def api(self, url, data):
        return self.client.post(url, json.dumps(data), content_type="application/json", HTTP_X_AGENT_TOKEN="test-agent-token",
                                HTTP_X_AGENT_NODE_ID=str(self.node.pk))

    def order(self, **more):
        return {"orders": [{"do": "abandon", "colony_id": str(self.colony.pk), "town_id": "555", "known_towns": ["101"], **more}]}

    def jobs(self):
        return Job._base_manager.filter(action_code=821)

    def test_one_job_for_each_colony(self):
        for _ in range(3):
            out = leaving.hand_over(self.ga, self.order())
        self.assertEqual((out["orders"][0]["do"], self.jobs().count()), ("leave", 1))
        inputs = json.loads(self.jobs().get().inputs_json)
        self.assertEqual({k: inputs[k] for k in ("city_id", "city_name", "piracy_colony", "position", "known_towns")},
                         {"city_id": "555", "city_name": "Polis [77:75]", "piracy_colony": str(self.colony.pk), "position": 4, "known_towns": ["101"]})
        self.jobs().update(status="error")
        leaving.hand_over(self.ga, self.order())
        self.assertEqual(self.jobs().count(), 1)                                  # not at once after one that ended
        self.jobs().update(created_at=timezone.now() - timedelta(minutes=11))
        leaving.hand_over(self.ga, self.order())
        self.assertEqual(self.jobs().count(), 2)

    def test_a_town_that_was_there_before_never(self):
        for wrong in ({"town_id": "101"}, {"known_towns": []}, {"town_id": ""}):
            leaving.hand_over(self.ga, self.order(**wrong))
        self.assertFalse(self.jobs().exists())

    def test_the_town_gone_frees_the_slot_and_calls_the_cycle(self):
        later = timezone.now() + timedelta(hours=1)
        Job._base_manager.filter(pk=self.job.pk).update(status="scheduled", scheduled_for=later)
        mine = Job._base_manager.bulk_create([Job(account=self.ga.account, game_account=self.ga, node=self.node, action_code=821, status="running", inputs_json="{}")])[0]
        body = {"game_account_id": str(self.ga.pk), "job_id": str(mine.pk)}
        for told in ({"what": "gone", "town_id": "101"}, {"what": "raid", "town_id": "555"}, {"what": "gone"}):
            self.assertFalse(self.api("/api/agent/piracy/step/", {**body, "report": told}).json()["ok"])
        self.job.refresh_from_db()
        self.assertEqual(self.job.scheduled_for, later)
        self.assertTrue(self.api("/api/agent/piracy/step/", {**body, "report": {"what": "gone", "town_id": "555"}}).json()["ok"])
        self.colony.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual(self.colony.status, "done")
        self.assertLessEqual(self.job.scheduled_for, timezone.now())

    def test_the_person_is_asked_without_the_service_and_the_game_has_the_last_word(self):
        body = {"type": "pirate", "display_type": "abandon", "image_b64": PNG, "game_account_id": str(self.ga.pk)}
        with patch("apps.game.api.agent.http_requests.post") as service, patch("apps.telegram.services.bot_api.send_photo", return_value={"ok": True}) as photo, \
                patch("apps.game.api.agent._resolve_telegram_chat_id", return_value="1"), patch("apps.orgs.services.captcha_goes_to_telegram", return_value=True):
            answer = self.api("/api/agent/captcha/challenge/", {**body, "extra_data": {"ask": "person", "city_id": "555"}}).json()
            self.assertFalse(service.called)
            self.assertIn("[77:75]", photo.call_args.kwargs["caption"])
            service.return_value.json.return_value = "ABCD"
            self.assertEqual(self.api("/api/agent/captcha/challenge/", {**body, "extra_data": {"city_id": "555"}}).json()["solution"], "ABCD")
        asked = CaptchaChallenge._base_manager.get(pk=answer["challenge_id"])
        self.assertEqual((answer["solution"], asked.status), (None, "pending"))
        self.assertGreater(asked.expires_at, timezone.now() + timedelta(seconds=280))
        sent = CaptchaChallenge._base_manager.exclude(pk=asked.pk).get()
        self.assertEqual(sent.outcome, ("secondary", "Sem confirmação"))
        for accepted, shown in ((True, "Aceito"), (False, "Recusado")):
            self.api(f"/api/agent/captcha/challenge/{sent.pk}/result/", {"accepted": accepted})
            sent.refresh_from_db()
            self.assertEqual(sent.outcome[1], shown)

    def test_the_last_six_show_the_image_and_the_letters(self):
        for n in range(8):
            c = CaptchaChallenge._base_manager.create(captcha_type="piracy", status="solved", solution=f"LETRA{n}", image_data=PNG, game_account=self.ga)
            CaptchaChallenge._base_manager.filter(pk=c.pk).update(created_at=timezone.now() - timedelta(minutes=9 - n))
        self.client.force_login(self.user)
        page = self.client.get("/captcha/").content.decode()
        self.assertEqual((page.count("data:image/png"), page.count("LETRA")), (6, 6))
        self.assertIn("LETRA7", page)
        self.assertNotIn("LETRA1<", page)
