"""N-309: a construction plan holds the next two levels it builds in each city; the game panel says which work
the reservation is for and what the plan still costs."""
import json

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot
from apps.jobs.models import ConstructionResourceReservation, Job
from apps.jobs.services import construction_preview as cp


def _rows(first, last, wood=1000):
    return [{"level": level, "costs": {"wood": wood * level, "wine": 0, "marble": 10 * level, "glas": 5 * level, "sulfur": 0}}
            for level in range(first, last + 1)]


def _city(shrine_level, upgrading=False, wood=30_000):
    return {"id": "1", "name": "Reinhardt", "tradegood": 3, "x": 1, "y": 1, "wood": wood, "wine": 0, "marble": 60_000, "crystal": 50, "sulfur": 0,
            "buildings": [{"building": "shrineOfOlympus", "level": shrine_level, "position": 5, "is_upgrading": upgrading},
                          {"building": "warehouse", "level": 10, "position": 6}]}


PLAN = [
    {"index": 1, "city_id": "1", "city_name": "Reinhardt", "building_id": "shrineOfOlympus", "building_name": "Santuário",
     "building_position": "5", "mode": "upgrade", "from_level": 20, "target_level": 30, "level_rows": _rows(21, 30)},
    {"index": 2, "city_id": "1", "city_name": "Reinhardt", "building_id": "warehouse", "building_name": "Armazém",
     "building_position": "6", "mode": "upgrade", "from_level": 10, "target_level": 12, "level_rows": _rows(11, 12, wood=100)},
]


class WindowTests(TestCase):
    def test_a_building_in_progress_holds_the_two_levels_after_it(self):
        window = cp.construction_window(PLAN, [_city(20, upgrading=True)])["1"]
        self.assertEqual(window["parts"], [["Santuário", 22, 23]])
        self.assertEqual(window["cost"]["wood"], 22_000 + 23_000)
        self.assertEqual(cp.window_label(window["parts"]), "Santuário 21→23")
        self.assertEqual(window["remaining"]["wood"], sum(1000 * level for level in range(22, 31)) + 1100 + 1200)

    def test_the_window_runs_into_the_next_step(self):
        window = cp.construction_window(PLAN, [_city(29)])["1"]
        self.assertEqual(cp.window_label(window["parts"]), "Santuário 29→30 · Armazém 10→11")

    def test_a_priority_counts_only_up_to_its_level(self):
        """N-446: Carcereiro's palace, put first up to 6, showed "6→7" with what both levels lack."""
        plan = [PLAN[0], {**PLAN[1], "priority_order": 1, "priority_level": 11}]
        window = cp.construction_window(plan, [_city(20)])["1"]
        self.assertEqual(cp.window_label(window["parts"]), "Armazém 10→11 · Santuário 20→21")
        self.assertEqual(window["cost"]["wood"], 1100 + 21_000)
        self.assertEqual(cp.window_label(cp.construction_window([PLAN[0], {**plan[1], "priority_level": 12}], [_city(20)])["1"]["parts"]),
                         "Armazém 10→12")

    def test_what_comes_after_is_what_the_agent_said(self):
        told = {"1": [[2, 11], [1, 21]]}
        self.assertEqual(cp.window_label(cp.construction_window(PLAN, [_city(20)], told=told)["1"]["parts"]),
                         "Armazém 10→11 · Santuário 20→21")
        self.assertEqual(cp.window_label(cp.construction_window(PLAN, [_city(20)], told={"1": "x"})["1"]["parts"]), "Santuário 20→22")
        # the priority changed after that cycle: it counts at once
        plan = [{**PLAN[0], "priority_order": 1, "priority_level": 22}, PLAN[1]]
        self.assertEqual(cp.window_label(cp.construction_window(plan, [_city(20)], told=told)["1"]["parts"]), "Santuário 20→22")
        self.assertEqual(cp.window_label([["Museu", 1, 2]]), "Museu novo→2")

    def test_reservations_count_the_stock_once(self):
        held = cp.window_reservations(PLAN, [_city(20, upgrading=True)])["1"]
        self.assertEqual(held["wood"], {"reserved_local": 30_000, "shortfall": 45_000 - 30_000})
        self.assertEqual(held["glas"], {"reserved_local": 50, "shortfall": 110 + 115 - 50})


class PlanJobTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True)
        node = Node.objects.create(name="agente", transport="https")
        self.account = Account.objects.create(node=node, label="Conta", email="c@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, server_id="s1-br",
                                             server_language="br", server_number=1, name="Greed")
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, military={}, base_snapshot={},
                                       cities=[_city(20, upgrading=True)])
        self.job = Job.objects.create(account=self.account, game_account=self.ga, node=node, action_code=1002, status="scheduled",
                                      inputs_json=json.dumps({"construction_plan_steps": PLAN}), timeout_sec=1800)

    def test_creating_the_plan_holds_the_window_not_the_whole_plan(self):
        from apps.jobs.views.create import JobSubmitView

        JobSubmitView._create_construction_reservations(self.job, cp.ConstructionPlanPreview(
            steps=PLAN, totals={}, reserved_local={}, missing={}, base_seconds=0, adjusted_seconds=0, notes=[]))
        rows = {row.resource: row for row in ConstructionResourceReservation.objects.filter(job=self.job)}
        self.assertEqual((rows["wood"].reserved_local_amount, rows["wood"].shortfall_amount), (30_000, 15_000))
        self.assertEqual(rows["wood"].city_name, "Reinhardt")

    def test_the_panel_says_which_work_and_what_the_plan_still_costs(self):
        for resource, local, short in (("wood", 30_000, 15_000), ("glas", 50, 175)):
            ConstructionResourceReservation.objects.create(job=self.job, account=self.account, game_account=self.ga, city_id="1",
                                                           city_name="Reinhardt", resource=resource,
                                                           reserved_local_amount=local, shortfall_amount=short)
        self.client.force_login(self.user)
        html = self.client.get("/game/").content.decode()
        self.assertIn("construction_label: 'Santuário 21→23'", html)
        self.assertIn("construction_plan_remaining: ", html)
        self.assertIn("construction_reserved_shortfall: 175", html)      # crystal ("glas") now reaches the panel
        self.assertIn("Restante do plano:", html)
