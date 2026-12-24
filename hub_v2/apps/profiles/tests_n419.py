"""N-419: the Workshop's choices reach the job that runs -- editing edits, a repeat is asked about, and a preset changed
after it ran says so and takes the place of the old loop."""
import json

from django.urls import reverse

from apps.jobs.models import Job
from apps.jobs.services import duplicates
from apps.jobs.tests_n321 import LOOP, Base
from apps.profiles.models import Preset, PresetAction, PresetGameAccount
from apps.profiles.services import execute_preset, running_otherwise

WORKSHOP = 1203
UNIT = {"attack_max": 0, "defense_max": 0}


def units(*keys, **over):
    return [{"key": key, **UNIT, **over} for key in keys]


class WorkshopBase(Base):
    def form(self, targets, **extra):
        return {"unit_targets_json": json.dumps(targets), "priority_mode": "offensive_first", "min_gold_reserve": "45000000", **extra}

    def inputs(self, targets, **extra):
        from apps.jobs.views.create import upgrade_units_inputs
        return upgrade_units_inputs(self.form(targets, **extra))

    def saved(self, job):
        return json.loads(Job.objects.get(pk=job.pk).inputs_json)

    def preset(self, code, inputs):
        preset = Preset.objects.create(name="Melhorar Unidades")
        PresetGameAccount.objects.create(preset=preset, game_account=self.ga)
        PresetAction.objects.create(preset=preset, action_code=code, action_name="x", order=1, inputs_json=json.dumps(inputs),
                                    per_account_json=json.dumps({"__mode__": "all"}))
        return preset

    def run_preset(self, preset, **data):
        return self.client.post(reverse("profiles:preset-execute", args=[preset.pk]), data, HTTP_HX_REQUEST="true")


class JobFormTests(WorkshopBase):
    def test_editing_changes_the_running_job_instead_of_making_another(self):
        job = self.make(WORKSHOP, {**self.inputs(units("fundeiro", "hoplita")), "city_id": "10"})
        resp = self.submit(WORKSHOP, self.form(units("hoplita"), edit_job_id=str(job.pk)))
        self.assertContains(resp, "Ver job")
        self.assertEqual(self.active(WORKSHOP).count(), 1)
        after = self.saved(job)
        self.assertEqual([t["key"] for t in after["unit_targets"]], ["hoplita"])
        self.assertEqual((after["city_id"], after["__pending_patch"]["unit_targets"][0]["key"]), ("", "hoplita"))

    def test_a_second_one_is_asked_about_and_never_kept_beside_the_first(self):
        self.submit(WORKSHOP, self.form(units("fundeiro", "hoplita")))
        self.assertEqual(self.active(WORKSHOP).count(), 1)
        resp = self.submit(WORKSHOP, self.form(units("hoplita", "balao")))
        self.assertEqual(self.active(WORKSHOP).count(), 1)
        self.assertContains(resp, "Substituir")
        self.assertNotContains(resp, "Criar também")
        self.assertContains(resp, "Fundeiro")
        self.assertContains(resp, "Balão-Bombardeiro")
        self.submit(WORKSHOP, self.form(units("hoplita", "balao")), decision="replace")
        only = self.active(WORKSHOP).get()
        self.assertEqual([t["key"] for t in json.loads(only.inputs_json)["unit_targets"]], ["hoplita", "balao"])


    def test_the_job_page_tells_what_it_researches(self):
        job = self.make(WORKSHOP, self.inputs(units("hoplita", attack_max=5)))
        page = self.client.get(f"/jobs/{job.pk}/")
        self.assertContains(page, "data-workshop-config")
        self.assertContains(page, "ataque até 5 · defesa")
        self.assertContains(page, "Ataque primeiro")


class DifferenceTests(WorkshopBase):
    def test_the_units_are_told_by_name(self):
        rows = duplicates.differences(WORKSHOP, self.inputs(units("hoplita", "balao", attack_max=5)), self.inputs(
            units("hoplita", "fundeiro"), min_gold_reserve="10000000"))
        row = next(r for r in rows if r["label"] == "Unidades")
        self.assertEqual(([u["name"] for u in row["removed"]], [u["name"] for u in row["added"]]), (["Fundeiro"], ["Balão-Bombardeiro"]))
        self.assertEqual([(u["name"], u["note"]) for u in row["changed"]], [("Hoplita", "ataque até 5, defesa até o máximo")])
        self.assertEqual(sum(r["label"] == "Unidades" for r in rows), 1)
        self.assertIn(("10.000.000", "45.000.000"), [(r.get("old"), r.get("new")) for r in rows])
        everything = duplicates.differences(WORKSHOP, self.inputs([]), self.inputs(units("hoplita")))
        self.assertEqual([(r["old"], r["new"]) for r in everything], [("1 escolhidas", "todas")])


class PresetTests(WorkshopBase):
    def test_a_preset_changed_after_it_ran_shows_what_still_runs_and_takes_its_place(self):
        preset = self.preset(WORKSHOP, self.inputs(units("hoplita", "fundeiro")))
        execute_preset(preset)
        old = self.active(WORKSHOP).get()
        page = reverse("profiles:preset-running", args=[preset.pk])
        self.assertEqual(self.client.get(page).content.strip(), b"")                    # running as saved: nothing to say
        preset.actions.update(inputs_json=json.dumps(self.inputs(units("hoplita"))))
        self.assertContains(self.client.get(page), "Fundeiro")
        self.assertEqual(self.active(WORKSHOP).get().pk, old.pk)                        # looking changes nothing

        asked = self.run_preset(preset)
        self.assertEqual((asked["HX-Retarget"], asked["HX-Reswap"]), ("#job-modal-body", "innerHTML"))
        self.assertIn("open-modal-jobcreate", asked["HX-Trigger"])
        self.assertNotContains(asked, "Criar também")
        self.assertEqual(self.active(WORKSHOP).get().pk, old.pk)

        done = self.run_preset(preset, dup_decision="update")
        self.assertEqual(done.status_code, 204)
        self.assertIn("presetRan", done["HX-Trigger"])
        new = self.active(WORKSHOP).get()
        self.assertNotEqual(new.pk, old.pk)
        self.assertEqual([t["key"] for t in json.loads(new.inputs_json)["unit_targets"]], ["hoplita"])
        self.assertEqual(self.client.get(page).content.strip(), b"")

    def test_updating_makes_nothing_where_nothing_runs(self):
        preset = self.preset(WORKSHOP, self.inputs(units("hoplita")))
        self.run_preset(preset, dup_decision="update")
        self.assertEqual(self.active(WORKSHOP).count(), 0)

    def test_a_leftover_beside_the_right_one_is_stopped(self):
        preset = self.preset(WORKSHOP, self.inputs(units("hoplita")))
        self.make(WORKSHOP, self.inputs(units("fundeiro")))
        right = self.make(WORKSHOP, self.inputs(units("hoplita")))
        self.assertEqual(len(running_otherwise(preset)), 1)
        self.run_preset(preset, dup_decision="update")
        self.assertEqual(self.active(WORKSHOP).get().pk, right.pk)

    def test_other_loops_may_be_kept_side_by_side(self):
        preset = self.preset(30, {"interval_minutes": 60, "notify_telegram": True})
        self.make(30, {"interval_minutes": 240, "notify_telegram": True})
        self.assertContains(self.run_preset(preset), "Criar também")
        self.run_preset(preset, dup_decision="all")
        self.assertEqual(self.active(30).count(), 2)
        self.assertEqual(running_otherwise(preset), [])                                 # the person chose to keep both

    def test_a_loop_running_as_the_preset_is_left_alone(self):
        preset = self.preset(30, {"interval_minutes": 60, "notify_telegram": True})
        execute_preset(preset)
        resp = self.run_preset(preset)
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(self.active(30).count(), 1)
        self.assertEqual(self.active(LOOP).count(), 0)
