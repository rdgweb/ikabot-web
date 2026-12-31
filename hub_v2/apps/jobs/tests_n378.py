"""N-378: the raids a character has going, so each takes its part of the merchant ships."""
import json

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.jobs.models import Job
from apps.orgs import scope
from apps.orgs.services import default_organization


class RaidShareTests(TestCase):
    def setUp(self):
        self.org = default_organization()
        self.token = scope.activate(self.org)
        self.node = Node.objects.create(name="n378", transport="https", agent_version="0.6.43", agent_last_seen_at=timezone.now())
        self.account = Account.objects.create(node=self.node, label="Lobby", email="t@example.com")
        self.greed = GameAccount.objects.create(account=self.account, name="Greed", lobby_account_id=1,
                                                server_id="s78-br", server_language="br", server_number=78)
        self.other = GameAccount.objects.create(account=self.account, name="Outro", lobby_account_id=2,
                                                server_id="s78-br", server_language="br", server_number=78)

    def tearDown(self):
        scope.deactivate(self.token)

    def raid(self, ga, target, status="scheduled", code=1008):
        return Job.objects.create(account=self.account, game_account=ga, node=self.node, action_code=code,
                                  status=status, inputs_json=json.dumps({"target_city_id": target}))

    def share(self, job):
        headers = {"HTTP_X_AGENT_TOKEN": self.node.new_agent_token, "HTTP_X_AGENT_NODE_ID": str(self.node.pk)}
        return self.client.get(f"/api/agent/jobs/{job.pk}/raid-share/", **headers)

    def test_counts_one_per_target_of_the_character(self):
        asking = self.raid(self.greed, "23967", status="running")
        self.raid(self.greed, "23968")                      # Manitoba, waiting for the blockade
        self.raid(self.greed, "23968", status="queued")     # the same raid's next job
        self.raid(self.greed, "99999", status="finished")   # over
        self.raid(self.other, "11111")                      # another character
        self.raid(self.greed, "22222", code=15)             # not a raid
        r = self.share(asking)
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.json()["raids"], r.json()["targets"]), (2, ["23967", "23968"]))

    def test_alone(self):
        self.assertEqual(self.share(self.raid(self.greed, "23967", status="running")).json()["raids"], 1)


class HeldShipsTests(RaidShareTests):
    """Every job that loads merchant ships asks how many are a raid's part; the Movimentos tab shows the split."""

    def setUp(self):
        super().setUp()
        from apps.game.models import AccountSnapshot
        AccountSnapshot.objects.create(account=self.account, game_account=self.greed, cities=[],
                                       base_snapshot={"max_transporters": 215, "free_transporters": 100, "free_freighters": 0})

    def headers(self):
        return {"HTTP_X_AGENT_TOKEN": self.node.new_agent_token, "HTTP_X_AGENT_NODE_ID": str(self.node.pk)}

    def test_parts_in_port_are_held(self):
        from apps.jobs.services.raid_ships import ship_plan
        plan = ship_plan({"free_freighters": 6, "max_transporters": 210}, [{"target": "95562"}])
        self.assertEqual((plan["reserve"], plan["share"]), (21, 189))
        from apps.jobs.services.raid_ships import held_ships
        varennes = self.raid(self.greed, "23967")
        Job.objects.filter(pk=varennes.pk).update(inputs_json=json.dumps(
            {"target_city_id": "23967", "_phase": "check_battle", "_transporters_sent": 96}))
        manitoba = self.raid(self.greed, "23968")
        self.assertEqual(held_ships(str(self.greed.pk))["held"], 96)            # Manitoba's part, all in port
        self.assertEqual(held_ships(str(self.greed.pk), str(manitoba.pk))["held"], 0)   # it may use its own
        r = self.client.get("/api/agent/ships/held/", {"game_account_id": str(self.greed.pk)}, **self.headers())
        self.assertEqual(r.json()["held"], 96)
        share = self.share(manitoba).json()
        self.assertEqual((share["share"], share["reserve"], share["held_by_others"]), (96, 22, 0))

    def test_nothing_held_without_raids(self):
        r = self.client.get("/api/agent/ships/held/", {"game_account_id": str(self.greed.pk)}, **self.headers())
        self.assertEqual(r.json()["held"], 0)

    def test_dynamic_reserve_return_and_release(self):
        from apps.combat.models import RaidFleetPolicy
        from apps.game.models import AccountSnapshot
        from apps.jobs.services.raid_ships import held_ships
        from apps.worldintel.services.raid_queue import capacities
        key = str(self.greed.pk)
        now = int(timezone.now().timestamp())
        route = dict(is_own=True, mission="transport", fleet={"transport": 24}, event_time=now+600, event_id=11)
        old = dict(route, mission="plunder", target={"cityId": "23967"}, event_time=now-2)
        movements = {"movement_details": [route, route, old, dict(route, event_id=12, is_own=False),
                                          dict(route, event_id=13, event_time=now-1)]}
        AccountSnapshot.objects.filter(game_account=self.greed).update(base_snapshot={"max_transporters":210},
                                                                       movements=movements)
        raid = self.raid(self.greed, "23967")
        Job.objects.filter(pk=raid.pk).update(inputs_json=json.dumps(dict(
            target_city_id="23967", _phase="wait_movements", _transporters_sent=210)))
        self.assertEqual(held_ships(key)["held"], 189)
        response = self.share(raid).json()
        self.assertEqual((response["transporting"], response["reserve"], response["departure_percent"]), (24,21,90))
        RaidFleetPolicy.objects.create(game_account=self.greed, distribution_percent=20, departure_percent=80)
        response = self.share(raid).json()
        self.assertEqual((response["share"], response["reserve"],response["departure_percent"]), (168,42,80))
        self.assertEqual(capacities([key])[key],168*500)
        self.assertEqual(held_ships(key)["held"],168)
        Job.objects.filter(pk=raid.pk).update(status="finished")
        self.assertEqual(held_ships(key)["held"],0)

    def test_only_merchant_retry_can_advance(self):
        from datetime import timedelta
        from apps.jobs.services.raid_ships import recheck_waiting_raids
        source = self.raid(self.greed,"1",status="finished")
        job = self.raid(self.greed,"1")
        other = self.raid(self.greed,"2")
        later = timezone.now()+timedelta(minutes=30)
        Job.objects.filter(pk=other.pk).update(scheduled_for=later)
        Job.objects.filter(pk=job.pk).update(source_job_id=source.pk,scheduled_for=later,inputs_json=json.dumps(
            dict(_phase="send", _ships_retry=dict(source=str(source.pk),free=130,minimum=171,held=0))))
        recheck_waiting_raids(self.greed.pk,170)
        job.refresh_from_db()
        self.assertEqual(job.scheduled_for,later)
        recheck_waiting_raids(self.greed.pk,186)
        job.refresh_from_db()
        other.refresh_from_db()
        self.assertLess(job.scheduled_for,later)
        self.assertEqual(other.scheduled_for,later)

    def test_return_restores_the_full_hold_and_preserves_the_second_target(self):
        from apps.jobs.services.raid_ships import held_ships
        from apps.game.models import AccountSnapshot
        snapshot = AccountSnapshot.objects.get(game_account=self.greed)
        now = int(timezone.now().timestamp())
        raid = self.raid(self.greed, "23967")
        self.raid(self.greed, "23968")
        Job.objects.filter(pk=raid.pk).update(inputs_json=json.dumps(
            dict(target_city_id="23967", _phase="wait_movements", _transporters_sent=96)))
        for eta, expected in [(now + 60, 96), (now - 1, 192)]:
            snapshot.movements = {"movement_details": [
                dict(mission="plunder", is_own=True, is_returning=True, event_time=eta, origin={"cityId": "23967"})]}
            snapshot.save()
            self.assertEqual(held_ships(str(self.greed.pk))["held"], expected)
            self.assertEqual(self.share(raid).json()["held_by_others"], 96)

    def test_the_ships_of_a_colony_show_in_movements_and_stay_out_of_the_raids(self):
        """N-443: with and without a raid going."""
        from django.contrib.auth import get_user_model
        from apps.game.models import AccountSnapshot
        from apps.piracy.models import PiracyColony
        from django.core.cache import cache

        cache.clear()
        user = get_user_model().objects.create_user("rodrigo443", password="x", is_staff=True)
        AccountSnapshot.objects.update_or_create(game_account=self.greed, defaults={
            "account": self.account, "base_snapshot": {"free_transporters": 60, "max_transporters": 60},
            "movements": {"movement_details": [], "captured_at": int(timezone.now().timestamp())}})
        PiracyColony._base_manager.create(game_account=self.greed, status="waiting", ships=9, moved_at=timezone.now(), next_at=timezone.now())
        self.client.force_login(user)
        html = self.client.get("/game/").content.decode()
        self.assertIn("Mercantes reservados", html)
        self.assertIn("Fundar colônia · 9", html)
        self.assertNotIn("Distribuição · 0", html)
        body = self.share(self.raid(self.greed, "70440")).json()
        self.assertEqual((body["share"], body["reserve"], body["held_by_others"]), (45, 6, 9))
        cache.clear()
        html = self.client.get("/game/").content.decode()
        self.assertIn("Fundar colônia · 9", html)
        self.assertIn("Distribuição · 6", html)

    def test_the_movements_tab_shows_the_split(self):
        from django.contrib.auth import get_user_model
        from django.core.cache import cache
        cache.clear()
        user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True)
        self.client.force_login(user)
        self.raid(self.greed, "23967")
        self.raid(self.greed, "23968")
        response = self.client.get("/game/")
        card = next(c for c in response.context["account_cards"] if str(c["game_account_id"]) == str(self.greed.pk))
        rs = card["moves"]["raid_ships"]
        self.assertEqual((rs["kept"], rs["share"], rs["reserve"], len(rs["rows"])), (214, 96, 22, 2))


class PlanOfChainTests(RaidShareTests):
    """The arrival of an ordinary transport must never sort the whole jobs table to find a plan it does not have."""

    def test_the_plan_of_a_chain(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from apps.jobs.services.plan_jobs import plan_of_chain
        root = self.raid(self.greed, "1", code=3)
        with CaptureQueriesContext(connection) as queries:
            self.assertIsNone(plan_of_chain(root.pk))
        self.assertFalse([q["sql"] for q in queries if "root_job_id\" = " in q["sql"] and "ORDER BY" in q["sql"]])
        first = self.raid(self.greed, "2", code=1002)
        second = self.raid(self.greed, "3", code=1002)
        for job, hour in ((first, 1), (second, 2)):
            Job.objects.filter(pk=job.pk).update(root_job_id=root.pk, created_at=timezone.now().replace(hour=hour))
        first.refresh_from_db()
        self.assertEqual(plan_of_chain(root.pk), first)
        self.assertEqual(plan_of_chain(second.pk), second)
