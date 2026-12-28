from django.test import TestCase

from apps.accounts.models import Node, Account, GameAccount
from .models import Job, WorkflowRun
from .services.archive import prune_history, manual_archive, inactive
from .services.workflows import create_job_with_workflow
from .services.campaigns import revive_campaign


class ArchiveTests(TestCase):
    def setUp(self):
        node = Node.objects.create(name="archive")
        account = Account.objects.create(node=node, label="Test", email="test@example.com", password_enc="x")
        ga = GameAccount.objects.create(account=account, lobby_account_id=1, server_id="s1-br",
                                        server_language="br", server_number=1, name="Test")
        self.ga = ga
        self.args = dict(account=account, game_account=ga, node=node, action_code=16, inputs={})
        self.root = create_job_with_workflow(**self.args, status="queued")
        self.wf = self.root.workflow
        self.qs = type(self.wf).objects.filter(pk=self.wf.pk)

    def add(self, status):
        return create_job_with_workflow(**self.args, source_job=self.root, start_new_run=True, status=status)

    def test_retention_keeps_live_and_root_and_latest_closed(self):
        Job.objects.filter(pk=self.root.pk).update(status="finished")
        live = self.add("scheduled")
        old = self.add("finished")
        self.add("finished")
        WorkflowRun.objects.filter(workflow=self.wf).update(status="finished")
        self.qs.update(status="finished")
        self.assertFalse(inactive(self.qs).exists())
        self.assertEqual(prune_history(self.wf.pk, 1), 1)
        self.assertEqual(list(Job.objects.filter(archived_at__isnull=False).values_list("pk", flat=True)), [old.pk])
        self.assertTrue(Job.objects.filter(pk=live.pk, status="scheduled").exists())
        self.assertEqual(prune_history(self.wf.pk, 1), 0)

    def test_manual_archive_stops_jobs_and_restore_does_not_restart(self):
        self.add("scheduled")
        self.add("running")
        self.assertEqual(manual_archive(self.qs), 1)
        self.assertEqual(Job.objects.filter(status="cancelled").count(), 3)
        self.assertIsNone(revive_campaign(self.root.pk))
        self.qs.update(archived_at=None)
        self.assertFalse(Job.objects.exclude(status="cancelled").exists())
        with self.assertRaises(ValueError):
            create_job_with_workflow(**self.args, source_job=self.root, status="scheduled", trigger_type="agent_reschedule")

    def test_list_and_detail_do_not_cancel_excess_runs(self):
        from django.test import RequestFactory
        from unittest.mock import patch
        from .views.jobs import WorkflowRunsPartialView, WorkflowListView
        self.add("scheduled")
        with patch("apps.settings_app.utils.get_int_setting", return_value=1):
            from django.contrib.auth import get_user_model
            request = RequestFactory().get("/")
            request.user = get_user_model().objects.create_superuser(username="test", email="admin@test.dev", password="test")
            response = WorkflowRunsPartialView().get(request, pk=self.wf.pk)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(hasattr(WorkflowListView, "_prune_runs_for_workflows"))
        self.assertFalse(Job.objects.filter(status="cancelled").exists())
        self.assertFalse(WorkflowRun.objects.filter(archived_at__isnull=False).exists())

    def test_manual_restore_does_not_revive_a_finished_campaign_root(self):
        self.add("scheduled")
        Job.objects.filter(pk=self.root.pk).update(status="finished")
        manual_archive(self.qs)
        self.qs.update(archived_at=None)
        self.assertIsNone(revive_campaign(self.root.pk))

    def test_reserved_queue_and_unrelated_workflow(self):
        import json
        from apps.worldintel.services.raid_queue import reserve_workflow
        item = {"city": "123", "name": "Teste"}
        reserved = reserve_workflow(self.ga, item)
        other = reserve_workflow(self.ga, {"city": "124", "name": "Outro"})
        Job.objects.filter(pk=self.root.pk).update(action_code=1008, inputs_json=json.dumps({"raid_queue": [item]}))
        manual_archive(self.qs)
        reserved.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(reserved.status, "cancelled")
        self.assertIsNotNone(reserved.archived_at)
        self.assertEqual(other.status, "waiting")
        self.assertIsNone(other.archived_at)

    def test_delayed_agent_cannot_finish_or_reschedule_after_archive(self):
        from types import SimpleNamespace
        from .api.agent import JobStatusView, RescheduleJobView
        manual_archive(self.qs)
        for view, data in [(JobStatusView(), {"status": "finished"}),
                           (RescheduleJobView(), {"delay_seconds": 30})]:
            response = view.post(SimpleNamespace(data=data), self.root.pk)
            self.assertEqual(response.status_code, 409)
        self.assertEqual(Job.objects.count(), 1)
        self.root.refresh_from_db()
        self.assertEqual(self.root.status, "cancelled")
