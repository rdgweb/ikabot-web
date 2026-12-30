"""N-436: no automatic rest in the last days of the piracy ranking, only for the account whose piracy job is on."""
import json
from datetime import timedelta

from django.core.cache import cache
from django.db import OperationalError
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.accounts.services.rest import PIRACY_NOTE, advance, configure, piracy_window, sweep_piracy
from apps.accounts.tests_n361_rest import _city, _owner
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs.models import Organization


@override_settings(AGENT_ALLOWED_IPS="", ALLOWED_HOSTS=["hub.example.com", "testserver"])
class PiracyRestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        self.org = Organization.objects.create(name="Pirates", slug="pirates")
        self.user = _owner("pirates", self.org)
        self.node = Node.objects.create(name="agent-pirates", transport="https", organization=self.org)
        self.account = Account.objects.create(node=self.node, label="Lobby P", email="p-lobby@example.com",
                                              password_enc="enc", organization=self.org)
        self.ga, self.other = (GameAccount.objects.create(
            account=self.account, lobby_account_id=436 + n, server_id=f"s7{n}-br", server_language="br",
            server_number=70 + n, name=name) for n, name in enumerate(("Pirata", "Mercador")))
        for ga in (self.ga, self.other):
            AccountSnapshot.objects.create(account=self.account, game_account=ga, military={}, base_snapshot={"gold": 1000},
                                           cities=[_city(100000, 100)])
            configure(ga, enabled=True)

    def _piracy(self, hours_left, **inputs):
        """The piracy job, that read the ranking two hours ago."""
        read = self.now - timedelta(hours=2)
        return Job.objects.create(
            account=self.account, game_account=self.ga, node=self.node, action_code=17, status="scheduled",
            inputs_json=json.dumps({"piracy_highscore_time_left": int((hours_left + 2) * 3600),
                                    "piracy_highscore_updated_at": int(read.timestamp()), **inputs}))

    def _due(self, ga, **fields):
        fields.setdefault("rest_next_at", self.now - timedelta(minutes=1))
        GameAccount._base_manager.filter(pk=ga.pk).update(**fields)
        ga.refresh_from_db()

    def test_inside_the_window_only_the_pirate_does_not_rest(self):
        self._piracy(60)
        for ga in (self.ga, self.other):
            self._due(ga)
            advance(ga, self.now)
        self.assertIsNone(self.ga.rest_until)
        self.assertTrue(self.ga.rest_note.startswith(PIRACY_NOTE))
        self.assertAlmostEqual((self.ga.rest_next_at - self.now).total_seconds() / 3600, 60, delta=2)
        self.assertIsNotNone(self.other.rest_until)
        advance(self.ga, self.now + timedelta(hours=5))
        self.assertEqual([row["by"] for row in self.ga.rest_log], [PIRACY_NOTE])      # written once

    def test_the_window_is_the_one_of_the_job(self):
        job = self._piracy(100)
        self.assertGreater(piracy_window(self.ga, self.now)[0], self.now)             # 72 h by default
        Job._base_manager.filter(pk=job.pk).update(inputs_json=json.dumps({**json.loads(job.inputs_json), "final_phase_hours": 120}))
        self.assertLess(piracy_window(self.ga, self.now)[0], self.now)
        self.assertIsNone(piracy_window(self.other, self.now))

    def test_a_rest_never_crosses_the_start_of_the_window(self):
        self._piracy(72 + 3)
        self._due(self.ga)
        advance(self.ga, self.now)
        self.assertAlmostEqual((self.ga.rest_until - self.now).total_seconds() / 3600, 3, delta=.01)

    def test_a_rest_too_short_to_fit_before_the_window_is_put_off(self):
        self._piracy(72.25)
        self._due(self.ga)
        advance(self.ga, self.now)
        self.assertIsNone(self.ga.rest_until)
        self.assertIn("reta final", self.ga.rest_note)

    def test_the_heartbeat_wakes_an_account_resting_inside_the_window_and_brings_its_jobs_back(self):
        until = self.now + timedelta(hours=4)
        self._due(self.ga, rest_started_at=self.now - timedelta(hours=1), rest_until=until)
        held = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=100,
                                  status="scheduled", scheduled_for=until + timedelta(minutes=10), inputs_json="{}")
        self.assertEqual(sweep_piracy(self.node.pk, self.now), 0)
        self._piracy(50)
        self.assertEqual(sweep_piracy(self.node.pk, self.now), 1)
        self.ga.refresh_from_db(), held.refresh_from_db()
        self.assertIsNone(self.ga.rest_until)
        self.assertTrue(self.ga.rest_note.startswith(PIRACY_NOTE))
        self.assertLess(held.scheduled_for, self.now + timedelta(minutes=10))
        self.assertTrue(self.ga.rest_enabled)
        self.assertEqual((self.ga.rest_every_min_hours, self.ga.rest_length_max_hours), (24, 8))

    def test_when_the_ranking_ends_or_piracy_stops_the_usual_interval_counts_again(self):
        job = self._piracy(10)
        sweep_piracy(self.node.pk, self.now)
        after = self.now + timedelta(hours=10, minutes=5)
        sweep_piracy(self.node.pk, after)
        self.ga.refresh_from_db()
        self.assertEqual(self.ga.rest_note, "")
        self.assertTrue(24 <= (self.ga.rest_next_at - after).total_seconds() / 3600 <= 48)
        self.assertIn("retomado", self.ga.rest_log[0]["by"])

        self._piracy(30)
        Job._base_manager.filter(pk=job.pk).delete()
        sweep_piracy(self.node.pk, self.now)
        Job._base_manager.filter(action_code=17).update(status="cancelled")
        sweep_piracy(self.node.pk, self.now)
        self.ga.refresh_from_db()
        self.assertEqual(self.ga.rest_note, "")

    def test_the_card_says_until_when(self):
        self._piracy(20)
        sweep_piracy(self.node.pk, self.now)
        self.client.force_login(self.user)
        page = self.client.get(reverse("game:dashboard")).content.decode()
        end = timezone.localtime(piracy_window(self.ga, self.now)[1])
        self.assertEqual(page.count("sem descanso até"), 1)
        self.assertIn(f"sem descanso até {end:%d/%m %H:%M}", page)


@override_settings(AGENT_ALLOWED_IPS="", ALLOWED_HOSTS=["hub.example.com", "testserver"])
class ClaimConflictTests(TransactionTestCase):
    """Another request changing the same job between the reading and the lock is not an error for the agent."""

    def test_a_busy_job_is_read_again(self):
        from unittest.mock import patch

        org = Organization.objects.create(name="Busy", slug="busy")
        node = Node.objects.create(name="agent-busy", transport="https", organization=org)
        account = Account.objects.create(node=node, label="L", email="busy@example.com", password_enc="enc", organization=org)
        Job.objects.create(account=account, node=node, action_code=100, status="queued", inputs_json="{}")
        from django.db.models import QuerySet

        real, calls = QuerySet.select_for_update, []

        def busy(queryset, *args, **kwargs):
            if queryset.model is Job:
                calls.append(1)
                if len(calls) == 1:
                    raise OperationalError(1020, "Record has changed since last read in table 'jobs_job'")
            return real(queryset, *args, **kwargs)

        with patch.object(QuerySet, "select_for_update", busy):
            response = self.client.post("/api/agent/jobs/claim/", {"slots": 1}, content_type="application/json", HTTP_X_AGENT_TOKEN=node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(node.pk))
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertGreaterEqual(len(calls), 2)
