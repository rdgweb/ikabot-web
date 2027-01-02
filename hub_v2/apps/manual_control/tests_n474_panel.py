"""N-474: the panel over the game in a manual control -- what it tells, to whom, and the jobs it creates."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.espionage.models import SpyReport
from apps.game.models import AccountSnapshot
from apps.jobs.models import ConstructionResourceReservation, Job
from apps.manual_control import gateway, panel, services
from apps.orgs.models import Membership
from apps.orgs.scope import current_organization
from apps.settings_app.utils import set_setting
from apps.worldintel.models import PlayerMark, WorldDump, WorldDumpCity, WorldDumpIsland

from .tests import GATEWAY, _Base as Base

NOW = timezone.now


def city(pk, name, x, y, buildings=(), **stock):
    return {"id": pk, "name": name, "x": x, "y": y, "island_id": pk, "tradegood": 2, "warehouse_capacity": 100_000,
            "max_resources": {k: 100_000 for k in panel.RESOURCES}, "resource_production_per_hour": 120, "tradegood_production_per_hour": 60,
            "wine_consumption": 0, "wood": 50_000, "wine": 50_000, "marble": 50_000, "crystal": 50_000, "sulfur": 50_000, **stock,
            "buildings": [{"position": i, "building": b, "level": level, "is_upgrading": False} for i, (b, level) in enumerate(buildings)]}


GATE = {"ROOT_URLCONF": "config.gateway_urls", "MIDDLEWARE": [], "ALLOWED_HOSTS": [".gw.test", "testserver"], **GATEWAY}


@override_settings(**GATE)
class _PanelBase(Base):
    def setUp(self):
        super().setUp()
        cache.clear()
        Node.objects.filter(pk=self.node.pk).update(agent_version="0.25.0")
        self.ga.refresh_from_db()
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, cities=[
            city(44, "Longe", 10, 10, [("townHall", 20), ("warehouse", 12)], marble=90_000),
            city(55, "Perto", 49, 50, [("townHall", 24), ("safehouse", 8)], marble=2_000)],
            base_snapshot={"free_transporters": 9, "max_transporters": 90, "gold": 1000})
        self.dump = WorldDump.objects.create(account=self.account, game_account=self.ga, captured_at=NOW())
        self.island = WorldDumpIsland.objects.create(dump=self.dump, island_id="32", x=50, y=50)
        self.enemy("88", "Teste", "42")
        self.session = self._active()
        self.host = f"{self.session.token}.gw.test"
        self.client.cookies[gateway.COOKIE_NAME] = "ok"
        patcher = patch.object(services, "cookie_ok", side_effect=lambda session, value: value == "ok")
        patcher.start()
        self.addCleanup(patcher.stop)

    def enemy(self, pk, owner, owner_id, **data):
        WorldDumpCity.objects.create(dump=self.dump, island=self.island, game_city_id=pk, name=f"Cidade {pk}", owner_name=owner, owner_id=owner_id, type="city")
        return SpyReport.objects.create(game_account=self.ga, report_id=pk, target_city_id=pk, target_city_name=f"Cidade {pk}", target_owner=owner,
                                        target_owner_id=owner_id, target_x=50, target_y=50, mission_id=5, result_status="sucesso",
                                        data_json={"wood": 500_000, "marble": 300_000, **data}, expires_at=NOW() + timedelta(days=1))

    def get(self, name, **query):
        return self.client.get(f"/__ikabot/panel/{name}", query, HTTP_HOST=self.host)

    def post(self, name, header="panel", **data):
        more = {"HTTP_X_REQUESTED_WITH": header} if header else {}
        return self.client.post(f"/__ikabot/panel/{name}", data, HTTP_HOST=self.host, **more)

    def confirm(self, kind, city):
        plan = self.get(f"plan/{kind}", city=city).json()
        self.assertNotIn("error", plan)
        return plan, self.post(f"do/{kind}", city=city, stamp=plan["stamp"]).json()

    def job(self, code):
        job = Job.objects.get(action_code=code)
        self.assertEqual(job.game_account_id, self.ga.pk)
        return json.loads(job.inputs_json)


class ReadingTests(_PanelBase):
    def test_the_account_comes_with_the_panels_numbers(self):
        data = self.get("account").json()
        self.assertEqual([c["name"] for c in data["cities"]], ["Longe", "Perto"])
        self.assertEqual(data["ships"]["free"], 9)
        self.assertEqual(data["totals"]["marble"][0], 92_000)
        hall = data["cities"][0]["buildings"]["0"]
        self.assertEqual((hall[1], hall[2]), ("buildings/townhall.png", 20))
        self.assertGreater(hall[3]["wood"], 0)
        self.assertGreater(hall[4], 3600)
        self.assertLessEqual(set(hall[3]), set(panel.RESOURCES))
        self.assertIsNone(current_organization())

    def test_what_is_kept_for_a_work_and_what_is_missing(self):
        job = self._job(status="scheduled")
        ConstructionResourceReservation.objects.create(job=job, account=self.account, game_account=self.ga, city_id="55", resource="marble",
                                                       reserved_local_amount=2_000, shortfall_amount=8_000)
        marble = next(c for c in self.get("account").json()["cities"] if c["id"] == "55")["res"]["marble"]
        self.assertEqual((marble["have"], marble["need"], marble["way"]), (2_000, 10_000, 0))

    def test_no_other_character_is_named(self):
        GameAccount.objects.filter(pk=self.other.pk).update(server_id="s9-br", server_number=9, name="Irmã Secreta")
        AccountSnapshot.objects.create(account=self.account, game_account=self.other, cities=[city(77, "Casa da Irmã", 50, 50)])
        WorldDumpCity.objects.create(dump=self.dump, island=self.island, game_city_id="77", owner_name="Irmã Secreta", owner_id="7", type="city")
        PlayerMark.objects.create(organization=self.node.organization, server_id="s9-br", kind="friend", owner_id="7", owner_name="Irmã Secreta")
        for name in ("account", "world"):
            self.assertNotIn("Irm", self.get(name).json().__str__())

    def test_movements_say_where_they_land_and_what_they_carry(self):
        from apps.game.views import dashboard

        def row(returning, origin, target, cargo):
            return {"label": "x", "state": "", "returning": returning, "arrives_at": 9, "kind": "plunder" if returning else "transport", "ship_count": 1,
                    "origin": {"name": origin, "city_id": origin}, "target": {"name": target, "city_id": target},
                    "cargo": [{"key": k, "amount": n} for k, n in cargo.items()], "cargo_total": sum(cargo.values())}

        real = dashboard.character_card
        rows = {"military": [row(True, "A", "Z", {"glass": 7})], "transports": [row(False, "A", "B", {"wood": 5})]}
        with patch.object(dashboard, "character_card", lambda ga: (lambda card: {**card, "moves": {**card["moves"], **rows}})(real(ga))):
            moves = self.get("account").json()["moves"]
        self.assertEqual([(m["ends"], m["cargo"]) for m in moves], [(["A", "Z"], {"crystal": 7}), (["B", "A"], {"wood": 5})])

    def test_levels_of_every_island(self):
        WorldDumpIsland.objects.filter(pk=self.island.pk).update(wood_level=35, resource_type=4, resource_level=30, miracle_level=5)
        cache.clear()
        self.assertEqual(self.get("world").json()["islands"], [[50, 50, 35, 4, 30, 5]])

    def test_it_wears_the_accounts_theme(self):
        from apps.game.models import DashboardCardPref

        self.assertEqual((self.get("account").json()["theme"], self.get("theme").status_code), ({}, 404))
        cache.clear()
        DashboardCardPref.objects.create(user=self.user, game_account=self.ga, settings={"theme": "black_gold", "background": "image", "accent": "red;}"})
        theme = self.get("account").json()["theme"]
        self.assertEqual((theme["accent"], theme["night"], len(theme["image"])), ("#c9a227", True, 10))
        self.assertEqual(self.get("theme")["Content-Type"], "image/jpeg")
        DashboardCardPref.objects.update(settings={"background": "color", "color1": "#240007", "accent": "#400750"})
        self.assertEqual(panel._theme(self.ga, self.user), {"accent": "#400750", "night": False, "back": ["#240007", "#240007"], "image": ""})
        other = get_user_model().objects.create_user("colega", password="x")
        self.assertEqual(panel._theme(self.ga, other), {})                         # each player sees their own

    def test_targets_and_friends_of_this_world(self):
        self.enemy("99", "Amiga", "43")
        PlayerMark.objects.create(organization=self.node.organization, server_id="s9-br", kind="friend", owner_id="43", owner_name="Amiga")
        data = self.get("world").json()
        rows = [dict(zip(panel.TARGET_ROW, t)) for t in data["targets"]]
        self.assertEqual([(t["id"], t["x"], t["res"], t["state"]) for t in rows], [("88", 50, [500_000, 0, 300_000, 0, 0], "")])
        self.assertEqual(data["friends"], [["99", 50, 50, "Amiga"]])

    def test_another_organization_is_never_told_about(self):
        from apps.orgs.models import Organization
        other = Organization.objects.create(name="Outra", slug="outra")
        node = Node.objects.create(name="n2", organization=other)
        account = Account.objects.create(node=node, organization=other, label="B", email="b@example.com", password_enc="x")
        ga = GameAccount.objects.create(account=account, lobby_account_id=9, server_id="s9-br", server_language="br", server_number=9, name="Deles")
        SpyReport.objects.create(game_account=ga, report_id="66", target_city_id="66", target_owner="Alvo deles", target_owner_id="4", target_x=50, target_y=50,
                                 mission_id=5, result_status="sucesso", data_json={"wood": 900_000}, expires_at=NOW() + timedelta(days=1))
        self.assertNotIn("66", [t[0] for t in self.get("world").json()["targets"]])

    def test_only_the_browser_of_the_session_reads_and_only_while_it_lasts(self):
        self.client.cookies[gateway.COOKIE_NAME] = "no"
        for name in ("account", "world", "panel.js", "avatar", "img/units/hoplita.png"):
            self.assertEqual(self.get(name).status_code, 403)
        self.client.cookies[gateway.COOKIE_NAME] = "ok"
        services.end(self.session, "closed")
        self.assertEqual(self.get("account").status_code, 403)

    def test_reading_is_not_using_the_session(self):
        before = (self.session.last_request_at, self.session.expires_at)
        self.get("account")
        self.get("world")
        self.session.refresh_from_db()
        self.assertEqual((self.session.last_request_at, self.session.expires_at), before)

    def test_the_world_is_gathered_once_for_everyone(self):
        with patch.object(panel, "_targets", wraps=panel._targets) as gather:
            self.get("world")
            answer = self.client.get("/__ikabot/panel/world", HTTP_HOST=self.host, HTTP_ACCEPT_ENCODING="gzip")
            self.assertEqual(gather.call_count, 1)
            self.assertEqual(answer.status_code, 200)
            self.confirm("spy", "88")
            self.get("world")
            self.assertEqual(gather.call_count, 2)                             # what was just asked shows at once

    def test_pictures_come_only_from_the_games_art(self):
        answer = self.get("img/units/hoplita.png")
        self.assertEqual((answer.status_code, answer["Content-Type"]), (200, "image/png"))
        for name in ("img/units/../../css/output.css", "img/../../../manage.py", "img/units/x.png", "img/combat/a.png", "img/units/hoplita.css"):
            self.assertEqual(self.get(name).status_code, 404, name)


class PageTests(_PanelBase):
    def test_the_page_brings_the_panel_and_keeps_the_tag_for_when_it_fails(self):
        script = gateway.page_script(self.session)
        self.assertIn(f'src="/__ikabot/panel/panel.js?v={panel.version()}"', script)
        self.assertIn("setTimeout(pill,8000)", script)
        body = self.get("panel.js").content.decode()
        self.assertTrue(body.startswith("window.__ikabotControl&&(window.__ikabotControl.css="))
        for word in ("automação", "IkaHub"):
            self.assertNotIn(word, body)

    def test_it_can_be_switched_off(self):
        set_setting(panel.SETTING_KEY, "0")
        script = gateway.page_script(self.session)
        self.assertNotIn("panel.js", script)
        self.assertIn("if(0)", script)
        self.assertEqual(self.get("account").status_code, 404)

    def test_how_it_was_left_comes_back_clean(self):
        self.post("prefs", prefs=json.dumps({"fold": 1, "open": 0, "tab": "x", "shut": {"work": 1, "</script>": 1}, "evil": "</script>",
                                                 "place": {"spy": [12.7, "x"], "bar": [1], "other": [1, 2]}}))
        self.assertEqual(panel.prefs(self.session), {"fold": 1, "open": 0, "tab": 1, "plain": 0, "nolv": 0, "noroof": 0, "op": 100, "shut": {"work": 1}, "place": {"spy": [12, 0]}})
        self.assertIn('"shut": {"work": 1}', gateway.page_script(self.session))


class JobTests(_PanelBase):
    def test_spying_leaves_from_the_city_with_a_hideout(self):
        plan, done = self.confirm("spy", "88")
        self.assertEqual(plan["from"], "Perto")
        self.assertIn("encerrar o controle", done["ok"])
        job = self.job(panel.SPY)
        self.assertEqual((job["city_id"], job["target_city_id"], job["mission_id"], job["target_owner_id"]), ("55", "88", "5,6", "42"))
        self.assertEqual(self.dispatched, [])                                  # waits for the end of the control
        cache.clear()
        self.assertIn("Já tem espionagem", self.get("plan/spy", city="88").json()["error"])

    def test_a_raid_leaves_from_the_nearest_city(self):
        plan, done = self.confirm("raid", "88")
        self.assertEqual((plan["from"], plan["place"]), ("Perto", 0))
        self.assertIn("ok", done)
        self.assertEqual(self.job(1008)["target_city_id"], "88")
        self.assertEqual(self.dispatched, [])
        cache.clear()
        self.assertIn("Já tem saque", self.get("plan/raid", city="88").json()["error"])

    def test_what_is_missing_comes_from_who_has_to_spare(self):
        job = self._job(status="scheduled")
        ConstructionResourceReservation.objects.create(job=job, account=self.account, game_account=self.ga, city_id="55", resource="marble",
                                                       reserved_local_amount=2_000, shortfall_amount=8_000)
        Job.objects.filter(pk=job.pk).update(action_code=1002)
        plan, done = self.confirm("send", "55")
        self.assertEqual(plan["sends"], [{"from": "Longe", "res": {"marble": 8_000}}])
        self.assertIn("ok", done)
        sent = self.job(panel.SEND)
        self.assertEqual((sent["from_city"], sent["to_city"], sent["marble"], sent["confirm_arrival"]), ("44", "55", 8_000, True))
        cache.clear()
        self.assertIn("já está na fila", self.get("plan/send", city="55").json()["error"])

    def test_a_city_newer_than_the_map_can_be_spied(self):
        WorldDumpCity.objects.all().delete()
        self.confirm("spy", "88")
        job = self.job(panel.SPY)
        self.assertEqual((job["target_city_id"], job["target_owner"], job["target_owner_id"]), ("88", "Teste", "42"))

    def test_less_than_a_ship_is_not_sent(self):
        from apps.jobs.services.construction_preview import ORIGIN_RESERVE_DEFAULT

        shot = AccountSnapshot.objects.get(game_account=self.ga)
        shot.cities[0]["marble"] = ORIGIN_RESERVE_DEFAULT + 20
        shot.save()
        job = self._job(status="scheduled")
        ConstructionResourceReservation.objects.create(job=job, account=self.account, game_account=self.ga, city_id="55", resource="marble",
                                                       reserved_local_amount=2_000, shortfall_amount=8_000)
        self.assertIn("sobra", self.get("plan/send", city="55").json()["error"])

    def test_a_friend_is_refused(self):
        PlayerMark.objects.create(organization=self.node.organization, server_id="s9-br", kind="friend", owner_id="42", owner_name="Teste")
        cache.clear()
        for kind in ("raid", "spy"):
            self.assertIn("error", self.get(f"plan/{kind}", city="88").json())
            self.assertIn("error", self.post(f"do/{kind}", city="88", stamp="55-88").json())
        self.assertEqual(Job.objects.count(), 0)

    def test_who_only_looks_creates_nothing(self):
        Membership.objects.filter(user=self.user).update(role=Membership.VIEWER)
        for kind in panel.KINDS:
            self.assertIn("não cria jobs", self.get(f"plan/{kind}", city="88").json()["error"])
            self.assertIn("não cria jobs", self.post(f"do/{kind}", city="88", stamp="").json()["error"])
        self.assertEqual(Job.objects.count(), 0)

    def test_it_only_creates_what_was_seen_and_once(self):
        self.assertIn("mudaram", self.post("do/spy", city="88", stamp="velho").json()["error"])
        self.assertIn("Já pedido", self.post("do/spy", city="88", stamp="55-88").json()["error"])
        cache.clear()
        self.assertEqual(self.post("do/spy", header="", city="88", stamp="55-88").status_code, 403)   # another site
        self.assertEqual(Job.objects.count(), 0)


class SwitchTests(Base):
    def test_the_settings_turn_it_off_and_on(self):
        user = get_user_model().objects.create_superuser("dono", password="x")
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("settings_app:list")), "Painel dentro do jogo")
        for value, on in (("0", False), ("1", True)):
            self.client.post(reverse("settings_app:control-panel-toggle"), {"enabled": value})
            self.assertEqual(panel.enabled(), on)
