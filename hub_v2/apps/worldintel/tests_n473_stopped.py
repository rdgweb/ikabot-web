"""N-473: a raid that ends in an error keeps its queue: an interrupted one goes on by itself, a stopped one waits on the page."""
import json
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Node
from apps.jobs.models import Job, JobLog, Workflow
from apps.jobs.services.recovery import recover_stale_running_jobs
from apps.jobs.services.workflows import create_workflow

from .models import WorldDumpCity
from .services import raid_resume
from .services.raid_queue import queue_jobs, queue_panel
from .tests_n420 import TabTests as Base


class StoppedTests(Base):
    def setUp(self):
        super().setUp()
        Node.objects.update(agent_version="0.25.0")
        WorldDumpCity.objects.filter(game_city_id__in="12345").update(level=20)
        for city in WorldDumpCity.objects.all():
            city.owner_id = "4" + city.game_city_id
            city.save()
        self.org = self.account.organization

    def item(self, city, waiting=True):
        item = {"city": city, "island": "32", "owner": "4" + city, "name": "Alvo " + city, "source": "55", "origin": "Perto",
                "total": 400_000, "trip": 3600}
        if waiting:
            item["workflow"] = str(create_workflow(account=self.account, node=self.node, game_account=self.ga, action_code=1008,
                                                   status="waiting", inputs={"city_id": city}).pk)
        return item

    def queue(self, head, *waiting, status="error", **more):
        job = self.raid(head)
        wf = create_workflow(account=self.account, node=self.node, game_account=self.ga, action_code=1008, status="active", inputs={"city_id": head})
        job.workflow, job.status = wf, status
        job.inputs_json = json.dumps({"target_city_id": head, "island_id": "32", "source_city_id": "55", "_source_city_id": "55", "raid_position": 1,
                                      "raid_target": self.item(head, False), "raid_queue": [self.item(c) for c in waiting], "max_trips": 50, **more})
        job.save()
        return job

    def panel(self):
        return queue_panel(queue_jobs(self.org, "s78-br").order_by("-created_at"), raid_resume.stopped(self.org, "s78-br"))

    def act(self, job, action):
        return self.client.post(reverse("worldintel:raid-queue", args=[job.pk]), {"server_id": "s78-br", "action": action, "back": ""}, follow=True)

    def live(self):
        return [(j, json.loads(j.inputs_json)) for j in Job.objects.filter(action_code=1008, status__in=("queued", "scheduled", "running"))]

    def test_it_stays_on_the_page_with_the_reason(self):
        job = self.queue("1", "2", "3", _trips_done=10)
        JobLog.objects.create(job=job, level="warn", message="[Raid] Sem relatório recente. Interrompendo sem enviar outra viagem.")
        panel, = self.panel()
        self.assertEqual((panel["stopped"], panel["nobody"], len(panel["waiting"])), ("Sem relatório da batalha", False, 2))
        page = self.page()
        for text in ("Parada", "Sem relatório da batalha", "Retomar", "Encerrar", "Alvo 2"):
            self.assertContains(page, text)
        self.assertNotContains(page, 'value="pause"')

    def test_resume_goes_on_with_the_raid_that_stopped(self):
        job = self.queue("1", "2", _trips_done=10, _looted_total=900, raid_policy={"units": {"308": 1}})
        self.act(job, "restart")
        (new, data), = self.live()
        self.assertEqual((data["target_city_id"], data["_trips_done"], data["_looted_total"], data["_recovered"], data["raid_policy"]),
                         ("1", 10, 900, 1, {"units": {"308": 1}}))
        self.assertEqual((new.workflow_id, new.source_job_id, len(data["raid_queue"])), (job.workflow_id, job.pk, 1))
        self.assertEqual([p["stopped"] for p in self.panel()], [""])
        self.act(job, "restart")                                            # twice: nothing more
        self.assertEqual(len(self.live()), 1)

    def test_a_head_on_vacation_gives_way_and_the_others_on_vacation_stay(self):
        WorldDumpCity.objects.filter(game_city_id__in=["1", "2"]).update(state="vacation")
        job = self.queue("1", "2", "3")
        panel, = self.panel()
        self.assertEqual((panel["nobody"], [r["vacation"] for r in panel["rows"]]), (False, [True, True, False]))
        self.act(job, "restart")
        (new, data), = self.live()
        self.assertEqual((data["target_city_id"], [i["city"] for i in data["raid_queue"]], "_recovered" in data), ("3", ["2"], False))
        self.assertEqual(Workflow.objects.filter(status="cancelled").count(), 0)
        self.assertEqual(new.workflow_id, next(Workflow.objects.get(pk=i["workflow"]).pk for i in json.loads(job.inputs_json)["raid_queue"] if i["city"] == "3"))

    def test_with_everybody_on_vacation_nothing_is_lost(self):
        WorldDumpCity.objects.update(state="vacation")
        job = self.queue("1", "2", "3")
        self.assertTrue(self.panel()[0]["nobody"])
        self.assertContains(self.page(), "todos de férias")
        answer = self.act(job, "restart")
        self.assertIn("está de férias", " ".join(str(m) for m in answer.context["messages"]))
        self.assertEqual((self.live(), Workflow.objects.filter(status="waiting").count(), len(self.panel())), ([], 2, 1))

    def test_an_old_agent_does_not_repeat_a_departure(self):
        Node.objects.update(agent_version="0.24.0")
        job = self.queue("1", "2")
        self.assertIn("Atualize o agente", raid_resume.resume(job.pk))
        job2 = self.queue("3", _phase="wait_movements")
        self.assertEqual(raid_resume.resume(job2.pk), "")

    def test_resume_goes_to_the_end_of_a_queue_at_work(self):
        job = self.queue("1", "2")
        other = self.queue("3", "4", status="scheduled")
        self.assertEqual(raid_resume.resume(job.pk), "")
        (now, data), = self.live()
        self.assertEqual((now.pk, [i["city"] for i in data["raid_queue"]]), (other.pk, ["4", "1", "2"]))
        self.assertTrue(all(Workflow.objects.get(pk=i["workflow"]).status == "waiting" for i in data["raid_queue"]))
        self.assertEqual(len(self.panel()), 1)

    def test_what_was_archived_or_cancelled_does_not_come_back(self):
        job = self.queue("1", "2", "3")
        Workflow.objects.filter(pk=json.loads(job.inputs_json)["raid_queue"][0]["workflow"]).update(status="cancelled")
        self.assertEqual([r["name"] for r in self.panel()[0]["waiting"]], ["Alvo 3"])
        Workflow.objects.filter(pk=job.workflow_id).update(archived_at=timezone.now())
        self.assertEqual(self.panel(), [])

    def test_a_queue_that_failed_twice_shows_once(self):
        first = self.queue("1", "2", "3")
        data = json.loads(first.inputs_json)
        second = self.queue("1")
        Job.objects.filter(pk=second.pk).update(inputs_json=json.dumps(data))
        self.assertEqual([p["job"].pk for p in self.panel()], [second.pk])
        self.act(second, "close")
        self.assertEqual(self.panel(), [])

    def test_a_lone_failure_leaves_when_the_account_raided_again(self):
        job = self.queue("1")
        self.assertEqual(len(self.panel()), 1)
        later = self.queue("3", status="finished")
        self.assertEqual(self.panel(), [])
        later.delete()
        Job.objects.filter(pk=job.pk).update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.panel(), [])

    def test_it_waits_when_the_account_is_busy(self):
        job = self.queue("1", "2")
        self.queue("3", status="running")
        self.assertIn("outro saque", raid_resume.resume(job.pk))
        self.assertEqual(len(raid_resume.stopped(self.org, "s78-br")), 1)

    def test_close_cancels_only_what_was_waiting_in_it(self):
        job = self.queue("1", "2", "3")
        other = self.queue("5", "4", status="scheduled")
        self.act(job, "close")
        self.assertEqual(Workflow.objects.filter(status="cancelled").count(), 2)
        self.assertEqual(Workflow.objects.filter(status="waiting").count(), 1)
        self.assertEqual([p["job"].pk for p in self.panel()], [other.pk])

    def test_another_organization_cannot_touch_it(self):
        from django.contrib.auth import get_user_model
        from apps.orgs.models import Organization

        job = self.queue("1", "2")
        type(self.account).objects.filter(pk=self.account.pk).update(organization=Organization.objects.create(name="Outra", slug="outra-n473"))
        self.client.force_login(get_user_model().objects.create_user(username="alheio", password="pw"))
        self.client.post(reverse("worldintel:raid-queue", args=[job.pk]), {"server_id": "s78-br", "action": "close"})
        self.assertEqual(Workflow.objects.filter(status="cancelled").count(), 0)

    def orphan(self, **more):
        job = self.queue("1", "2", status="running", **more)
        stale = timezone.now() - timedelta(hours=2)
        Job.objects.filter(pk=job.pk).update(started_at=stale, last_heartbeat_at=stale, lease_expires_at=timezone.now() - timedelta(hours=1))
        recover_stale_running_jobs(node=self.node)
        job.refresh_from_db()
        return job

    def test_an_interrupted_raid_goes_on_by_itself(self):
        job = self.orphan(_phase="wait_movements", _trips_done=20, _last_loot={"wood": 5}, _return_pending=True)
        (new, data), = self.live()
        self.assertEqual((job.status, data["_recovered"], data["_trips_done"], new.source_job_id, len(data["raid_queue"])), ("cancelled", 1, 20, job.pk, 1))
        self.assertNotIn("_shipped_trip", data)
        self.assertEqual(new.workflow_run.trigger_type, "orphan_resume")
        self.assertIn("o saque continua no job", JobLog.objects.filter(job=job).latest("created_at").message)
        self.assertEqual([p["stopped"] for p in self.panel()], [""])

    def test_loot_already_sent_on_is_not_sent_twice(self):
        job = self.queue("1", "2", status="running", _phase="wait_movements", _trips_done=20, _last_loot={"wood": 5})
        Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=2, status="finished", source_job_id=job.pk)
        self.assertEqual(json.loads(raid_resume.after_interruption(job, now=timezone.now()).inputs_json)["_shipped_trip"], 20)

    def test_interrupted_with_an_old_agent_it_stops_on_the_page(self):
        Node.objects.update(agent_version="0.24.0")
        job = self.orphan()
        self.assertEqual((job.status, self.live(), self.panel()[0]["stopped"]), ("error", [], "O agente parou no meio"))

    def test_when_each_waiting_target_should_begin(self):
        from unittest.mock import patch

        WorldDumpCity.objects.filter(game_city_id="3").update(state="vacation")
        self.queue("1", "2", "3", "4", status="scheduled", _trips_done=0)
        with patch("apps.worldintel.services.raid_queue.capacities", return_value={str(self.ga.pk): 100_000}):
            panel, = self.panel()
        waits = [r["starts"] and round((r["starts"] - timezone.now()).total_seconds() / 60) for r in panel["waiting"]]
        self.assertEqual(waits, [4 * 165, None, 8 * 165])                     # 4 trips of 2 h + 45 min each; the one on vacation is passed by


for name in dir(Base):
    if name.startswith("test_"):
        setattr(StoppedTests, name, None)
del Base
