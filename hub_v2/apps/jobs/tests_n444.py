"""N-444: a plan changed while its job runs keeps the agent's marks on the right steps."""

import json
import uuid

from django.test import SimpleTestCase

from apps.jobs.services.construction_preview import plan_building_entry
from apps.jobs.services.plan_marks import RENUMBERED, agent_patch, lock_plan_job, renumber_steps
from apps.jobs.models import Job
from apps.jobs.tests_n185 import MergeTests as _Merge


class MarksTests(SimpleTestCase):
    def test_the_answer_of_the_running_agent_follows_the_new_numbers(self):
        inputs = {"skipped_step_indices": [2], "blocked_step_indices": [3]}
        renumber_steps(inputs, {1: 4, 2: 1, 3: 5}, running=True)
        self.assertEqual((inputs["skipped_step_indices"], inputs["blocked_step_indices"]), ([1], [5]))
        inputs = json.loads(json.dumps(inputs))
        patch = agent_patch(inputs, {"skipped_step_indices": [1, 2], "blocked_step_indices": [3],
                                     "unconfirmed_steps": {"9:3": {"n": 1}}, "construction_plan_steps": ["old"]})
        self.assertEqual(patch, {"skipped_step_indices": [1, 4], "blocked_step_indices": [5],
                                 "unconfirmed_steps": {"9:5": {"n": 1}}})
        self.assertNotIn(RENUMBERED, inputs)

    def test_two_changes_in_the_same_cycle(self):
        inputs = {}
        renumber_steps(inputs, {1: 2, 2: 3}, running=True)
        renumber_steps(inputs, {1: 1, 2: 5, 3: 4}, running=True)
        self.assertEqual(agent_patch(inputs, {"skipped_step_indices": [1, 2]}), {"skipped_step_indices": [4, 5]})

    def test_a_job_that_is_waiting_needs_nothing_later(self):
        inputs = {"blocked_step_indices": [1]}
        renumber_steps(inputs, {1: 2}, running=False)
        self.assertEqual(inputs, {"blocked_step_indices": [2]})
        self.assertEqual(agent_patch(inputs, {"blocked_step_indices": [2]}), {"blocked_step_indices": [2]})
        self.assertIsNone(agent_patch(inputs, None))

    def test_an_older_edit_does_not_bring_the_old_plan_back(self):
        inputs = {"__pending_patch": {"construction_plan_json": ["old"], "queue_strategy": "smart"}}
        renumber_steps(inputs, {1: 2}, running=True)
        self.assertEqual(inputs["__pending_patch"], {"queue_strategy": "smart"})

    def test_the_building_of_a_new_step_on_another_slot(self):
        city = {"buildings": [{"position": 20, "building": "winegrower", "level": 13}, {"position": 23, "building": "temple", "level": 1},
                              {"position": 3, "building": "warehouse", "level": 9}]}
        new = {"mode": "new", "preferred_position": "20"}
        self.assertEqual(plan_building_entry(city, {**new, "building_id": "temple"})["position"], 23)
        self.assertIsNone(plan_building_entry(city, {**new, "building_id": "warehouse"}))
        self.assertIsNone(plan_building_entry(city, {"mode": "upgrade", "building_position": "20", "building_id": "temple"}))


class RunningMergeTests(_Merge):
    def test_merge_while_the_job_runs_then_the_agent_answers(self):
        self.job.status = "running"
        self.job.save()
        self._merge([{"city_id": "1", "building_id": "barracks", "mode": "upgrade", "building_position": "6", "target_level": 3}])
        inputs = json.loads(self.job.inputs_json)
        now = {s["building_id"]: s["index"] for s in inputs["construction_plan_json"]}
        patch = agent_patch(inputs, {"skipped_step_indices": [2], "blocked_step_indices": [3]})
        self.assertEqual(patch, {"skipped_step_indices": [now["academy"]], "blocked_step_indices": [now["tavern"]]})

    def test_the_change_goes_to_the_job_that_took_over(self):
        self.job.status = "finished"
        self.job.save()
        heir = Job.objects.create(id=uuid.uuid4(), account=self.job.account, game_account=self.ga, node=self.job.node, action_code=1002,
                                  status="scheduled", inputs_json=self.job.inputs_json, timeout_sec=1800, root_job_id=self.root.pk)
        self.assertEqual(lock_plan_job(self.job).pk, heir.pk)

    def test_from_the_change_to_the_next_job_and_its_page(self):
        """The whole way: the plan changes while the job runs, the agent answers with the old numbers, and the next job
        has the marks on the right steps; its page goes by the level in the game."""
        from apps.game.models import AccountSnapshot
        from apps.jobs.views.jobs import JobListView

        self.job.status = "running"
        self.job.save()
        self._merge([{"city_id": "1", "building_id": "barracks", "mode": "upgrade", "building_position": "6", "target_level": 3}])
        node = self.ga.account.node
        response = self.client.post(f"/api/agent/jobs/{self.job.pk}/reschedule/",
                                    {"delay_seconds": 120, "inputs": {"skipped_step_indices": [2], "blocked_step_indices": [3]}},
                                    content_type="application/json", HTTP_X_AGENT_TOKEN=node.new_agent_token,
                                    HTTP_X_AGENT_NODE_ID=str(node.pk))
        self.assertEqual(response.status_code, 201, response.content)
        child = Job.objects.get(pk=response.json()["new_job_id"])
        inputs = json.loads(child.inputs_json)
        now = {s["building_id"]: s["index"] for s in inputs["construction_plan_json"]}
        self.assertEqual(len(now), 4)
        self.assertEqual((inputs["skipped_step_indices"], inputs["blocked_step_indices"]), ([now["academy"]], [now["tavern"]]))
        self.assertNotIn(RENUMBERED, inputs)

        AccountSnapshot.objects.create(game_account=self.ga, account=self.ga.account, **{"cities": [
            {"id": "1", "name": "Alfa", "buildings": [{"position": 4, "building": "academy", "level": 5}]},
            {"id": "2", "name": "Beta", "buildings": [{"position": 8, "building": "temple", "level": 22}]}]})
        shown = {s["building_id"]: s["status"] for s in JobListView._construction_display(child, logs=[])["all_steps"]}
        self.assertEqual(shown["academy"], "waiting")      # marked done, but it stands at 5 of 9
        self.assertEqual(shown["tavern"], "blocked")       # the temple on its slot is not the tavern
