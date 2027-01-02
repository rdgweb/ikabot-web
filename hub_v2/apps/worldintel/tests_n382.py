from datetime import timedelta
from unittest.mock import patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.espionage.models import SpyReport
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job, JobLog

from .models import WorldDump, WorldDumpCity, WorldDumpIsland
from .services.targets import raid_targets
from .views import WorldTargetRaidView


class RaidSelectionTests(TestCase):
    def test_legacy_single_raid_is_visible_and_accepts_a_queue_without_restarting(self):
        import json
        self.login_admin()
        self.node.agent_version = "0.12.0"
        self.node.save()
        self.submit(pick=self.pick+":44", target=["88:32:42"])
        job = Job.objects.get(action_code=1008)
        initial = dict(json.loads(job.inputs_json), _phase="wait_movements", _trips_done=4, _return_pending=True)
        self.assertNotIn("raid_position",initial)
        job.inputs_json = json.dumps(initial)
        job.status = "scheduled"
        job.save()
        panel = self.client.get(reverse("worldintel:targets"), {"view":"raid"})
        self.assertContains(panel, "Fila de A")
        self.assertContains(panel, "<b>4</b> saques")
        self.assertContains(panel, "Voltando")
        job.refresh_from_db()
        self.assertEqual(json.loads(job.inputs_json),initial)
        self.submit(raid_mode="queue",pick=self.pick+":55",target=["99:32:42"])
        job.refresh_from_db()
        self.assertEqual(Job.objects.filter(action_code=1008).count(),1)
        data = json.loads(job.inputs_json)
        self.assertEqual(data.pop("raid_position"),1)
        self.assertEqual([i["city"] for i in data.pop("raid_queue")],["99"])
        self.assertEqual(data,initial)

    def test_parallel_raid_requires_selecting_a_head(self):
        import json
        self.login_admin()
        self.node.agent_version="0.12.0"
        self.node.save()
        self.submit(pick=self.pick+":44")
        jobs = list(Job.objects.filter(action_code=1008))
        self.assertEqual(len(jobs),2)
        panel = self.client.get(reverse("worldintel:targets"), {"view":"raid"})
        self.assertContains(panel, "Usar como início da fila",count=2)
        for job in jobs:
            self.client.post(reverse("worldintel:raid-queue",args=[job.pk]),dict(server_id="s78-br",
                action="adopt",city_id=json.loads(job.inputs_json)["target_city_id"]))
            job.refresh_from_db()
        self.assertEqual(json.loads(jobs[0].inputs_json)["raid_position"],1)
        self.assertNotIn("raid_position",json.loads(jobs[1].inputs_json))

    def test_insert_and_reorder_during_trip_preserves_live_job_and_waiting_workflows(self):
        import json
        from apps.jobs.models import Workflow
        from apps.jobs.services.raid_ships import active_raids
        self.login_admin()
        self.node.agent_version = "0.10.0"
        self.node.save()
        AccountSnapshot.objects.update(base_snapshot={"max_transporters": 210})
        WorldDumpCity.objects.create(dump=WorldDump.objects.first(), island=WorldDumpIsland.objects.first(),
                                     game_city_id="77", owner_name="Teste", type="city")
        SpyReport.objects.create(game_account=self.ga, report_id="77", target_city_id="77",
            target_city_name="Nova", target_owner="Teste", target_owner_id="42", target_x=50, target_y=50,
            mission_id=5, result_status="sucesso", data_json={"wood":500000},
            expires_at=timezone.now()+timedelta(days=1))
        self.submit(raid_mode="queue", pick=self.pick+":44", target=["88:32:42"])
        job = Job.objects.get(action_code=1008)
        initial = dict(json.loads(job.inputs_json), _phase="wait_movements", _trips_done=3, _return_pending=True)
        job.inputs_json = json.dumps(initial)
        job.status = "scheduled"
        job.save()
        self.submit(raid_mode="queue", pick=self.pick+":55", target=["99:32:42"])
        job.refresh_from_db()
        job.status = "running"
        job.save()
        self.submit(raid_mode="next", pick=self.pick+":44", target=["77:32:42"])
        job.refresh_from_db()
        data = json.loads(job.inputs_json)
        self.assertEqual([item["city"] for item in data["raid_queue"]], ["77", "99"])
        self.assertEqual({**data, "raid_queue":[]}, initial)
        self.assertEqual(Workflow.objects.filter(status="waiting", root_job_id=None).count(), 2)
        self.assertEqual(len(active_raids([self.ga.pk])[self.pick]), 1)
        panel = self.client.get(reverse("worldintel:targets"), {"view":"raid", "hide_raided":"1"})
        self.assertContains(panel, "Fila de A")
        self.assertContains(panel, "6 viagens")
        self.assertContains(panel, "navegando")
        url = reverse("worldintel:raid-queue", args=[job.pk])
        self.client.post(url, {"server_id":"s78-br", "city_id":"99", "action":"up"})
        job.refresh_from_db()
        queue = json.loads(job.inputs_json)["raid_queue"]
        self.assertEqual([item["city"] for item in queue], ["99", "77"])
        response = self.client.post(f"/api/agent/jobs/{job.pk}/reschedule/",
            {"delay_seconds":120, "inputs":initial}, content_type="application/json",
            HTTP_X_AGENT_TOKEN=self.node.new_agent_token, HTTP_X_AGENT_NODE_ID=str(self.node.pk))
        self.assertEqual(response.status_code, 201)
        child = Job.objects.get(pk=response.json()["new_job_id"])
        self.assertEqual(json.loads(child.inputs_json)["raid_queue"], queue)
        self.assertEqual(child.workflow_id, job.workflow_id)

    def test_voyage_places_the_fleet_between_the_ports(self):
        from datetime import timedelta
        from types import SimpleNamespace
        from django.utils import timezone
        from .services.raid_queue import voyage
        now = timezone.now()
        job = SimpleNamespace(created_at=now - timedelta(minutes=30), scheduled_for=now + timedelta(minutes=92))
        stamp = now.timestamp()
        out = voyage(job, {"_phase": "check_battle"}, 7200, stamp)
        self.assertEqual((out["stage"], out["at"]), ("out", 25))
        cycle = SimpleNamespace(created_at=now, scheduled_for=now + timedelta(minutes=15))
        self.assertEqual(voyage(cycle, {"_phase": "check_battle"}, 7200, stamp)["stage"], "fight")
        back = voyage(job, {"_phase": "wait_movements", "_return_pending": True, "_return_eta": int(stamp) + 1800}, 7200, stamp)
        self.assertEqual((back["stage"], back["at"]), ("back", 25))
        self.assertEqual(voyage(job, {"_return_pending": True, "_loading": True}, 7200, stamp)["stage"], "loading")
        self.assertEqual(voyage(job, {}, None, stamp)["stage"], "port")

    def test_dragging_moves_a_waiting_target_and_ignores_a_bad_position(self):
        from .services.raid_queue import edit_pending
        data = {"raid_queue": [{"city": c} for c in "abcd"]}
        self.assertTrue(edit_pending(None, data, "a", "move", "2"))
        self.assertEqual([i["city"] for i in data["raid_queue"]], list("bcad"))
        for bad in ("9", "-1", "", None, "x"):
            self.assertFalse(edit_pending(None, data, "a", "move", bad))
        self.assertEqual([i["city"] for i in data["raid_queue"]], list("bcad"))

    def test_queue_totals_follow_the_trip_and_count_the_paused_apart(self):
        from .services.raid_queue import queue_totals
        def panel(label, paused=False):
            return {"paused": paused, "current": {"voyage": {"label": label}}}
        self.assertEqual(queue_totals([panel("Voltando"), panel("Indo"), panel("Voltando"), panel("Indo", True)]),
                         [("Indo", 1), ("Voltando", 2), ("Pausada", 1)])

    def test_targets_sort_both_ways_with_the_unknown_and_multi_last(self):
        from datetime import timedelta
        from django.utils import timezone
        from .services.targets import SORTS, sort_targets
        now = timezone.now()
        def target(name, total, trip, troops, owner, multi=False):
            return {"name": name, "total": total, "trip": trip, "troops": troops or 0, "ships": 0, "garrison_at": None if troops is None else now, "owner": owner, "ally": "",
                    "read_at": now - timedelta(hours=trip), "expires_at": now + timedelta(hours=trip), "multi": multi,
                    "resources": [{"key": k, "amount": total} for k in ("wood", "wine", "marble", "crystal", "sulfur")]}
        rows = [target("a", 100, 3, 5, "Zeca"), target("b", 300, 0, None, "ana"), target("c", 200, 1, 0, "Bia"),
                target("m", 900, 2, 0, "Caio", multi=True)]
        names = lambda *args: "".join(t["name"] for t in sort_targets(rows, [args or ("", False)]))
        self.assertEqual(names(), "bcam")
        self.assertEqual(names("", True), "acbm")
        self.assertEqual(names("near", False), "cabm")
        self.assertEqual(names("near", True), "acbm")
        self.assertEqual(names("weak", False), "cabm")
        self.assertEqual(names("owner", False), "bcam")
        self.assertEqual(names("owner", True), "acbm")
        for key, _label in SORTS:
            self.assertEqual(len(sort_targets(rows, [(key, False)])), 4)

    def test_the_sort_control_sits_on_the_list_and_keeps_the_choice(self):
        self.login_admin()
        page = self.client.get(reverse("worldintel:targets"), {"view": "raid", "res": "owner", "dir": "rev"})
        self.assertContains(page, '<option value="owner" selected>Jogador</option>', html=True)
        self.assertContains(page, '<input type="hidden" name="dir" value="rev">', html=True)
        self.assertEqual(self.client.get(reverse("worldintel:targets"), {"view": "raid", "res": "x"}).context["res"], "")

    def test_estimate_bounds_and_unknown_capacity(self):
        from .services.raid_queue import estimate
        self.assertIn("15 viagens · 30h", estimate(1523137, 3600, 105000))
        self.assertIn("49 viagens (limite)", estimate(10000000, 3600, 105000, 1, 100000))
        self.assertIn("Sem estimativa", estimate(1000, 0, 0))

    def test_confirmed_sailing_time_replaces_estimate_for_maintain(self):
        import json
        from apps.combat.models import RaidTraining
        self.submit(pick=self.pick+":44", target=["88:32:42"])
        job = Job.objects.get(action_code=1008)
        job.status = "running"
        job.inputs_json = json.dumps({**json.loads(job.inputs_json), "_phase":"wait_movements",
                                      "_return_pending":True, "_return_combat":123, "_loading":True})
        job.save()
        claim = RaidTraining.objects.create(game_account=self.ga, reference="combat:123",
                                            returning_until=timezone.now()+timedelta(hours=3))
        eta = int(timezone.now().timestamp()) + 3600
        response = self.client.post(f"/api/agent/jobs/{job.pk}/reschedule/",
            {"delay_seconds":3900,"inputs":{"_return_event":"7","_loading":False,"_return_eta":eta}},
            content_type="application/json", HTTP_X_AGENT_TOKEN=self.node.new_agent_token,
            HTTP_X_AGENT_NODE_ID=str(self.node.pk))
        self.assertEqual(response.status_code, 201, response.content)
        claim.refresh_from_db()
        self.assertEqual(claim.returning_until.timestamp(), eta)

    def test_edit_queue_between_steps(self):
        import json
        self.login_admin()
        self.node.agent_version = "0.10.0"
        self.node.save()
        self.submit(raid_mode="queue", pick=self.pick+":44")
        job = Job.objects.get(action_code=1008)
        url = reverse("worldintel:raid-queue", args=[job.pk])
        def control(action, city="88", server="s78-br", code=302):
            response = self.client.post(url, {"server_id":server, "city_id":city, "action":action})
            self.assertEqual(response.status_code, code)
            job.refresh_from_db()
            return json.loads(job.inputs_json)
        control("pause", server="s77-br", code=404)
        self.assertTrue(control("pause")["raid_paused"])
        self.assertFalse(control("resume")["raid_paused"])
        self.assertTrue(control("skip")["raid_skip"])
        self.assertEqual(control("remove", "99")["raid_queue"], [])
        job.status = "running"
        job.save()
        self.assertFalse(control("pause")["raid_paused"])

    def test_queued_raid_only_reserves_first_and_refreshes_second(self):
        import json
        from .services.raid_queue import advance
        from apps.jobs.services.raid_ships import active_raids
        self.node.agent_version = "0.10.0"
        self.node.save()
        self.submit(raid_mode="queue", origin_88=self.pick+":44", origin_99=self.pick+":55")
        job = Job.objects.get(action_code=1008)
        first = json.loads(job.inputs_json)
        self.assertEqual((first["target_city_id"], first["source_city_id"]), ("88", "44"))
        self.assertEqual(len(active_raids([self.ga.pk])[self.pick]), 1)
        self.assertEqual(next(r for r in self.rows() if r["city_id"]=="99")["queue_position"], 2)
        next_order = advance(job, dict(first, _looted_total=100, _trips_done=5))
        self.assertEqual((next_order["target_city_id"], next_order["source_city_id"]), ("99", "55"))
        self.assertNotIn("_looted_total", next_order)
        self.assertNotIn("_trips_done", next_order)
        self.assertEqual(next_order["raid_queue"], [])
        # N-403: the reading expires while a long queue works; the confirmed target is still raided
        SpyReport.objects.filter(target_city_id="99").update(expires_at=timezone.now()-timedelta(hours=1))
        self.assertEqual(advance(job, first)["target_city_id"], "99")
        SpyReport.objects.filter(target_city_id="99").delete()
        with self.assertRaises(ValueError):
            advance(job, first)

    def test_a_city_that_cannot_be_raided_gives_its_place_to_the_next(self):
        import json
        from apps.jobs.models import Workflow
        from .models import PlayerMark
        from .services.raid_queue import advance, reserve_workflow
        first, bad, good = ({"city": c, "island": "32", "owner": o, "name": n, "source": "44", "origin": "Longe",
                             "total": 1, "trip": 60} for c, o, n in (("1", "42", "A"), ("88", "42", "B"), ("99", "42", "C")))
        wf = reserve_workflow(self.ga, bad)
        reserve_workflow(self.ga, good)
        PlayerMark.objects.create(organization=self.account.organization, server_id="s78-br", owner_id="88",
                                  owner_name="88", kind=PlayerMark.KIND_IGNORE_CITY)
        data = {"target_city_id": "1", "raid_position": 1, "raid_target": first, "raid_queue": [bad, good]}
        job = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1008,
                                 status="running", inputs_json=json.dumps(data))
        order = advance(job, data)
        self.assertEqual((order["target_city_id"], order["raid_position"], order["raid_queue"]), ("99", 3, []))
        self.assertEqual(Workflow.objects.get(pk=wf.pk).status, "cancelled")
        self.assertTrue(JobLog.objects.filter(job=job, message__contains="B saiu da fila: alvo ignorado").exists())

    def test_expired_raid_requires_review_of_exact_stock_and_keeps_filters(self):
        from html.parser import HTMLParser

        class Stamps(HTMLParser):
            def handle_starttag(self, tag, attrs):
                fields = dict(attrs)
                if tag == "input" and fields.get("name", "").startswith("expired_"):
                    stamps[fields["name"]] = fields["value"]

        self.login_admin()
        expiry = timezone.now() - timedelta(days=2)
        reports = SpyReport.objects.filter(game_account=self.ga, mission_id=5)
        reports.update(expires_at=expiry)
        self.assertEqual(self.rows(), [])
        data = dict(back="view=raid&tab=expired&who=player:42&min=200000",
                    target=["99:32:42", "88:32:42"], pick=self.pick+":44")
        response = self.client.post(reverse("worldintel:raid-review"), {"server_id": "s78-br", **data})
        self.assertContains(response, "Estoque vencido", count=2)
        stamps = {}
        Stamps().feed(response.content.decode())
        self.assertEqual(set(stamps), {"expired_88", "expired_99"})
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        self.submit(**data)
        self.submit(**data, **stamps, bulk_confirmed="")
        self.submit(**{**data, "back": "tab=open"}, **stamps)
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        response = self.submit(**data, **stamps)
        self.assertURLEqual(response.url, reverse("worldintel:targets")+"?"+data["back"])
        self.assertEqual(Job.objects.filter(action_code=1008).count(), 2)
        self.assertEqual(reports.filter(expires_at=expiry).count(), 2)

    def test_expired_individual_and_queue_must_go_through_review(self):
        self.login_admin()
        self.node.agent_version = "0.16.7"
        self.node.save()
        reports = SpyReport.objects.filter(game_account=self.ga, mission_id=5)
        reports.update(expires_at=timezone.now() - timedelta(hours=1))
        data = dict(server_id="s78-br", back="tab=expired", pick=self.pick+":44")
        single = dict(city_id="99", island_id="32", owner_id="42")
        url = reverse("worldintel:raid-review")
        review = self.client.post(url, {**data, **single})
        self.assertContains(review, "Estoque vencido", count=1)
        self.client.post(reverse("worldintel:target-raid"), {**data, **single})
        queue = dict(**data, raid_mode="queue", target=["99:32:42", "88:32:42"])
        review = self.client.post(url, queue)
        self.assertContains(review, "Estoque vencido", count=2)
        stamps = {"expired_"+row["target"]["city_id"]:row["target"]["review_stamp"] for row in review.context["rows"]}
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        queue.update(stamps, bulk_confirmed="1")
        self.client.post(reverse("worldintel:target-raid"), {**queue, "expired_99": "stale"})
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        self.client.post(reverse("worldintel:target-raid"), queue)
        self.assertEqual(Job.objects.filter(action_code=1008).count(), 1)

    def test_queue_preview_does_not_dispatch_or_allow_old_agent(self):
        self.submit(raid_mode="queue", pick=self.pick+":44")
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        self.login_admin()
        response = self.client.post(reverse("worldintel:raid-review"), {
            "server_id": "s78-br", "raid_mode": "queue", "target": ["99:32:42", "88:32:42"],
            "pick": self.pick+":44"})
        self.assertContains(response, 'value="queue" checked')
        self.assertContains(response, "0.10.0")
        self.assertContains(response, 'data-move="up"', count=2)
        self.assertFalse(Job.objects.filter(action_code=1008).exists())

    def test_reschedule_uses_confirmed_order_and_is_idempotent(self):
        import json
        self.node.agent_version = "0.10.0"
        self.node.save()
        self.submit(raid_mode="queue", pick=self.pick+":44", target=["99:32:42", "88:32:42"])
        job = Job.objects.get(action_code=1008)
        self.assertEqual(json.loads(job.inputs_json)["target_city_id"], "99")
        job.status = "running"
        job.save()
        for _ in range(2):
            response = self.client.post(f"/api/agent/jobs/{job.pk}/reschedule/",
                {"delay_seconds":30,"inputs":{"_advance_raid":True,"target_city_id":"123"}},
                content_type="application/json", HTTP_X_AGENT_TOKEN=self.node.new_agent_token,
                HTTP_X_AGENT_NODE_ID=str(self.node.pk))
            self.assertEqual(response.status_code, 201, response.content)
        child = Job.objects.get(pk=response.json()["new_job_id"])
        self.assertEqual(json.loads(child.inputs_json)["target_city_id"], "88")
        self.assertNotEqual(job.workflow_id, child.workflow_id)
        self.assertEqual(child.workflow.root_job_id, child.pk)
        self.assertIsNone(child.source_job_id)
        self.assertEqual(Job.objects.filter(action_code=1008).count(), 2)

    def setUp(self):
        cache.clear()
        self.node = Node.objects.create(name="Agente", transport="https")
        self.account = Account.objects.create(node=self.node, label="A", email="a@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, name="A",
                                             server_id="s78-br", server_number=78, server_language="br")
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, cities=[
            {"id": 44, "x": 1, "y": 1, "name": "Longe"}, {"id": 55, "x": 49, "y": 50, "name": "Perto"}])
        dump = WorldDump.objects.create(account=self.account, game_account=self.ga, captured_at=timezone.now())
        island = WorldDumpIsland.objects.create(dump=dump, island_id="32", x=50, y=50)
        for cid in ("88", "99"):
            WorldDumpCity.objects.create(dump=dump, island=island, game_city_id=cid, owner_name="Teste", type="city")
            SpyReport.objects.create(game_account=self.ga, report_id=cid, target_city_id=cid, target_owner="Teste",
                                     target_owner_id="42", target_x=50, target_y=50, mission_id=5, result_status="sucesso",
                                     data_json={"wood": 500000}, expires_at=timezone.now()+timedelta(days=1))
        self.pick = str(self.ga.pk)

    def rows(self):
        return raid_targets(self.account.organization, "s78-br", min_total=1)["targets"]

    def submit(self, boosted=False, **data):
        request = RequestFactory().post("/", {"server_id": "s78-br", "back": "who=player:42&who=tag:AA&min=5&page=2",
                                               "bulk_confirmed": "1", "target": ["88:32:42", "99:32:42", "88:32:42"], **data})
        if boosted:
            request.META["HTTP_HX_REQUEST"] = "true"
        request.organization = self.account.organization
        request.session = {}
        request._messages = FallbackStorage(request)
        return WorldTargetRaidView().post(request)

    @patch("apps.telegram.api.webhook._create_raid_job", return_value=(True, "ok"))
    def test_manual_and_filters(self, create):
        self.assertEqual(self.rows()[0]["accounts"][0]["city_id"], "55")
        response = self.submit(pick=[self.pick, self.pick], **{"src_"+self.pick: "44"})
        self.assertEqual(create.call_count, 2)
        self.assertEqual({c.args[0] for c in create.call_args_list}, {"88", "99"})
        self.assertTrue(all(c.kwargs["source_city_id"] == "44" for c in create.call_args_list))
        self.assertURLEqual(response.url, reverse("worldintel:targets")+"?view=raid&who=player:42&who=tag:AA&min=5&page=2")

    @patch("apps.telegram.api.webhook._create_raid_job", return_value=(True, "ok"))
    def test_nearest_and_card(self, create):
        self.submit(pick=self.pick)
        self.assertEqual(create.call_args.kwargs["source_city_id"], "55")
        self.submit(target=[], city_id="88", island_id="32", owner_id="42", pick=self.pick+":44")
        self.assertEqual(create.call_args.kwargs["source_city_id"], "44")

    @patch("apps.espionage.api.views._choose_raid_account")
    @patch("apps.telegram.api.webhook._create_raid_job")
    def test_invalid_selection_never_falls_back(self, create, choose):
        self.submit(pick="invalid")
        self.submit(pick=self.pick+":123")
        self.submit(target=["88:31:42", "99:32:19", "123:32:42"])
        choose.assert_not_called()
        create.assert_not_called()

    def test_dispatch_after_stock_read(self):
        job = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1008,
                                 status="running", inputs_json='{"target_city_id":"88"}')
        def state():
            return next(t["state"] for t in self.rows() if t["city_id"] == "88")
        self.assertEqual(state(), "raiding")
        job.status = "error"
        job.save()
        self.assertEqual(state(), "new")
        JobLog.objects.create(job=job, message="[Raid] Exército enviado. Verificando batalha")
        self.assertEqual(state(), "raided")
        SpyReport.objects.filter(report_id="88").update(created_at=timezone.now()+timedelta(seconds=1))
        self.assertEqual(state(), "new")


    @patch("apps.telegram.api.webhook._create_raid_job", return_value=(True, "ok"))
    @patch("apps.espionage.api.views._choose_raid_account")
    @patch("apps.espionage.api.views._parse_enemy_intel", return_value={})
    def test_automatic_partial_result(self, parse, choose, create):
        choose.side_effect = [[], [{"ga_id": self.pick, "source_city_id": "44", "source_city_name": "Longe",
                                    "ga_name": "A"}]]
        self.submit()
        create.assert_called_once_with("99", "32", self.pick, source_city_id="44")

    def test_page_and_filtered_partial(self):
        from django.contrib.auth import get_user_model

        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="pw"))
        url = reverse("worldintel:targets")
        params = {"min": "100000", "who": ["player:42", "tag:AA"], "view": "raid"}
        response = self.client.get(url, params)
        self.assertContains(response, 'id="tgBulk"')
        self.assertContains(response, 'class="tg-sel"', count=2)
        self.assertContains(response, "who=player%3A42&amp;who=tag%3AAA")
        Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1008,
                           status="running", inputs_json='{"target_city_id":"88"}')
        cache.clear()
        response = self.client.get(url, {**params, "hide_raided": "1"}, HTTP_HX_TARGET="tg-list")
        self.assertContains(response, 'class="tg-sel"', count=1)
        self.assertContains(response, 'hide_raided=1')
        self.assertNotContains(response, 'id="tgBulk"')


    @patch("apps.telegram.api.webhook._create_raid_job", return_value=(True, "ok"))
    def test_origin_override_only_replaces_one_target(self, create):
        self.submit(pick=self.pick+":44", origin_99=self.pick+":55")
        self.assertEqual([(c.args[0], c.kwargs["source_city_id"]) for c in create.call_args_list],
                         [("88", "44"), ("99", "55")])
        create.reset_mock()
        self.submit(pick=self.pick+":44", origin_99=self.pick+":999")
        create.assert_called_once_with("88", "32", self.pick, source_city_id="44")

    def second_account(self):
        other = GameAccount.objects.create(account=self.account, lobby_account_id=2, name="B",
                                           server_id="s78-br", server_number=78, server_language="br")
        AccountSnapshot.objects.create(account=self.account, game_account=other, cities=[
            {"id": 66, "x": 48, "y": 50, "name": "Porto B"}])
        return str(other.pk)

    def review(self, **data):
        self.login_admin()
        return self.client.post(reverse("worldintel:raid-review"), {"server_id": "s78-br", **data})

    def test_the_review_switches_and_adds_accounts(self):
        other = self.second_account()
        page = self.review(target=["88:32:42"], origin_88=[self.pick+":44"])
        row = page.context["rows"][0]
        self.assertEqual((row["account"]["account"], row["source"], row["spare"]), ("A", "44", other))
        self.assertContains(page, f'value="{other}:"')
        page = self.client.post(reverse("worldintel:raid-review"), {
            "server_id": "s78-br", "target": ["88:32:42"], "origin_88": [other+":", self.pick+":"]})
        self.assertEqual([(r["account"]["account"], r["source"], r["spare"]) for r in page.context["rows"]],
                         [("B", "66", ""), ("A", "55", "")])
        self.assertFalse(Job.objects.exists())

    def test_the_review_knows_the_account_shared_by_all(self):
        other = self.second_account()
        page = self.review(target=["88:32:42", "99:32:42"], origin_88=other+":", origin_99=other+":")
        self.assertEqual((page.context["shared"]["ga_id"], page.context["shared"]["source"]), (other, "66"))
        page = self.client.post(reverse("worldintel:raid-review"), {
            "server_id": "s78-br", "target": ["88:32:42", "99:32:42"], "origin_88": other+":", "origin_99": self.pick+":"})
        self.assertNotIn("ga_id", page.context["shared"])

    @patch("apps.espionage.api.views._choose_raid_account", return_value=[])
    @patch("apps.espionage.api.views._parse_enemy_intel", return_value={})
    def test_a_target_nobody_beats_waits_for_an_account_and_stays_out_of_the_batch(self, parse, choose):
        page = self.review(target=["88:32:42", "99:32:42"], origin_99=self.pick+":")
        self.assertEqual([i["target"]["city_id"] for i in page.context["unassigned"]], ["88"])
        self.assertContains(page, 'name="pending" value="88:32:42"')
        self.assertContains(page, 'name="target"', count=1)
        self.assertFalse(page.context["blocked"])
        page = self.client.post(reverse("worldintel:raid-review"), {
            "server_id": "s78-br", "target": ["99:32:42"], "pending": ["88:32:42"],
            "origin_99": self.pick+":", "origin_88": self.pick+":44"})
        self.assertEqual([r["target"]["city_id"] for r in page.context["rows"]], ["99", "88"])
        with patch("apps.telegram.api.webhook._create_raid_job", return_value=(True, "ok")) as create:
            self.submit(target=["99:32:42"], pending=["88:32:42"], origin_99=self.pick+":", origin_88="")
        create.assert_called_once_with("99", "32", self.pick, source_city_id="55")

    @patch("apps.telegram.api.webhook._create_raid_job")
    def test_review_cannot_dispatch(self, create):
        self.submit(pick=self.pick, bulk_confirmed="")
        self.submit(pick=self.pick, boosted=True)
        create.assert_not_called()

    def login_admin(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_superuser(username="admin", password="pw"))

    def test_ignore_player_and_alliance_independently(self):
        from .models import PlayerMark
        self.login_admin()
        WorldDumpCity.objects.update(ally_tag="ABC")
        url = reverse("worldintel:target-ignore")
        targets = reverse("worldintel:targets")
        params = dict(server_id="s78-br", city_id="88", back="min=1&ignored=1")
        self.assertContains(self.client.get(targets, {"min": "1"}), "Ignorar aliança")
        for kind, name in [("ignore_player", "Teste"), ("ignore_tag", "ABC")]:
            response = self.client.post(url, {**params, "kind": kind, "name": name}, follow=True)
            self.assertNotContains(response, 'class="tg-sel"')
            self.assertContains(response, "Gerenciar ignorados")
        self.assertTrue(all(len(t["ignore_reasons"]) == 2 for t in self.rows()))
        with patch("apps.telegram.api.webhook._create_raid_job") as create:
            self.submit(pick=self.pick)
            create.assert_not_called()
        player = PlayerMark.objects.get(kind="ignore_player")
        self.client.post(url, {**params, "remove": player.pk})
        WorldDumpCity.objects.filter(game_city_id="99").update(ally_tag="DEF")
        self.assertEqual([r["city_id"] for r in self.rows() if r["ignored"]], ["88"])
        self.assertEqual(self.client.post(url, {**params, "kind": "multi", "name": "Teste"}).status_code, 404)
        self.assertEqual(self.client.post(url, {**params, "server_id": "other", "remove": PlayerMark.objects.get().pk}).status_code, 404)

    def test_scout_belongs_to_latest_stock_not_garrison(self):
        self.login_admin()
        other = GameAccount.objects.create(account=self.account, lobby_account_id=2, name="Bela", server_id="s78-br",
                                           server_number=78, server_language="br")
        new = SpyReport.objects.create(game_account=other, mission_id=5, report_id="201", target_city_id="88",
                                       result_status="sucesso", data_json={"wood": 123456}, expires_at=timezone.now()+timedelta(days=1))
        SpyReport.objects.create(game_account=self.ga, report_id="202", mission_id=6, target_city_id="88")
        row = next(t for t in self.rows() if t["city_id"] == "88")
        self.assertEqual((row["scout"], row["report_pk"], row["total"]), ("Bela", str(new.pk), 123456))
        page = self.client.get(reverse("espionage:list"), {"report": str(new.pk)})
        self.assertContains(page, "Descoberto por")
        self.assertEqual(list(page.context["object_list"]), [new])

    def test_ignore_city_then_restore_from_filtered_view(self):
        from .models import PlayerMark
        self.login_admin()
        url = reverse("worldintel:target-ignore")
        index = reverse("worldintel:targets")
        data = dict(server_id="s78-br", city_id="88", kind="ignore_city", name="88", back="min=1")
        normal = self.client.post(url, data, follow=True)
        self.assertContains(normal, 'class="tg-sel"', count=1)
        self.assertNotContains(normal, "Parar de ignorar")
        ignored = self.client.get(index, {"min":1, "ignored":1}, HTTP_HX_TARGET="tg-list")
        self.assertContains(ignored, "Parar de ignorar cidade", count=1)
        self.assertNotContains(ignored, 'class="tg-sel"')
        self.assertNotContains(ignored, "Selecionar todos")
        undo = self.client.post(url, dict(server_id="s78-br", remove=PlayerMark.objects.get().pk,
                                           back="min=1&ignored=1"), follow=True)
        self.assertContains(undo, "Nenhum alvo ignorado")
        self.assertContains(self.client.get(index, {"min":1}), 'class="tg-sel"', count=2)

    def test_independent_miracles(self):
        from apps.game.services.miracle_rules import agent_rules
        from apps.jobs.services.dispatch import build_payload
        self.login_admin()
        url = reverse("game:temples")
        page = self.client.get(url)
        self.assertContains(page, "Ataque de tropas")
        self.assertNotContains(page, "Por personagem")
        job = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=1008)
        self.assertEqual(build_payload(job)["miracle_rules"], {"troop_miracles": [], "fleet_miracles": []})
        for names in (["poseidon"], ["hermes"], ["poseidon", "hermes"], []):
            data = {"action": "shipping_rules", "independent_miracles": "1", "shipment_hermes": "on",
                    "fleet_poseidon": "on", **{"troop_" + name: "on" for name in names}}
            self.assertEqual(self.client.post(url, data).status_code, 302)
            self.assertEqual(build_payload(job)["miracle_rules"],
                             {"troop_miracles": ["Templo de " + name.title() for name in names],
                              "fleet_miracles": ["Templo de Poseidon"]})
            self.assertEqual(agent_rules(self.account.organization)["speed_miracles"], ["Templo de Hermes"])

    def test_shipping_and_defense_forms_do_not_overwrite_each_other(self):
        from apps.game.services.miracle_rules import rules_for
        self.login_admin()
        url = reverse("game:temples")
        self.client.post(url, {"action": "shipping_rules", "ship_share": "75", "min_ships": "40"})
        rules = rules_for(self.account.organization)
        self.assertTrue(rules["defense_on_attack"])
        self.assertFalse(rules["speed_on_shipments"])
        self.client.post(url, {"action": "defense_rules", "colossus_when_losing": "1"})
        rules = rules_for(self.account.organization)
        self.assertEqual((rules["ship_share"], rules["min_ships"]), (75, 40))
        self.assertFalse(rules["defense_on_attack"])
