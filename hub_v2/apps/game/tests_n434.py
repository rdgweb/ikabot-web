"""N-434: Poseidon goes when it saves the most, only for what leaves while it is on, and the panel shows it."""
import json
from datetime import datetime, timedelta, timezone as tz
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot, SeaDeparture
from apps.game.services import sea_windows
from apps.game.services.movements import account_movements
from apps.jobs.models import Job
from apps.orgs import scope
from apps.orgs.services import default_organization, preferences_of

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=tz.utc)
TS = int(NOW.timestamp())


def city(cid, x, name="Porto", **miracle):
    row = {"id": cid, "name": name, "x": x, "y": 50, "island_id": cid, "tradegood": 1, "buildings": []}
    if miracle:
        row["buildings"] = [{"building": "temple", "position": 5, "level": 20}]
        row["miracle_state"] = {"wonder_name": "Templo de Poseidon (Nível 5/5)", "activate_state": "enabled",
                                "wonder_effect": "Aumenta em 100% a velocidade", "duration_text": "Duração: 4h",
                                "cooldown_text": "Regeneração: 1D", "updated_at": NOW.isoformat(), **miracle}
    return row


def ago(**delta):
    return (NOW - timedelta(**delta)).isoformat()


class TempleStateTests(SimpleTestCase):
    def state(self, *cities, **kw):
        return sea_windows.temple_state(list(cities), now=NOW, **kw)

    def test_ready_none_and_effect(self):
        self.assertEqual(self.state(city(1, 50))["state"], "none")
        ready = self.state(city(1, 50, wonder_effect="Aumenta em 70% a velocidade"))
        self.assertEqual((ready["state"], ready["effect"]), ("ready", 0.7))

    def test_active_until_four_hours_after_the_activation(self):
        s = self.state(city(1, 50, duration_text="Ativado por 4h !", activate_state="hidden", updated_at=ago(hours=1)))
        self.assertEqual((s["state"], s["until"], s["ready_at"]), ("active", TS + 3 * 3600, TS + 23 * 3600))

    def test_after_the_bonus_it_regenerates_faster_with_more_temples(self):
        on = {"duration_text": "Ativado por 4h !", "activate_state": "hidden", "updated_at": ago(hours=5)}
        self.assertEqual(self.state(city(1, 50, **on))["ready_at"], TS + 19 * 3600)
        four = self.state(*[city(i, 50 + i, **on) for i in range(4)])
        self.assertEqual((four["state"], four["ready_at"]), ("regen", TS + 3600))

    def test_the_countdown_of_the_game_moves_on_with_the_clock(self):
        s = self.state(city(1, 50, activate_state="hidden", updated_at=ago(hours=2),
                            cooldown_text="Regeneração: 1D Tempo restante de regeneração: 6h 30m"))
        self.assertEqual((s["state"], s["ready_at"]), ("regen", TS + int(4.5 * 3600)))
        self.assertEqual(self.state(city(1, 50, activate_state="hidden", updated_at=ago(hours=7),
                                         cooldown_text="Tempo restante de regeneração: 6h 30m"))["state"], "ready")


class RaidLegTests(SimpleTestCase):
    def legs(self, minutes=0, **inputs):
        data = {"target_city_id": "9", "source_city_id": "1", "multi_trip": True, "max_trips": 5, "_travel_seconds": 7200, **inputs}
        found = sea_windows.raid_legs([(json.dumps(data), NOW + timedelta(minutes=minutes))], NOW, {"1": "Porto", "9": "Alvo"})
        return [(leg["kind"], (leg["at"] - TS) // 60) for leg in found]

    def test_from_each_phase(self):
        self.assertEqual(self.legs(_phase="send"), [("raid_out", 0), ("raid_back", 155), ("raid_out", 277)])
        self.assertEqual(self.legs(62, _phase="check_battle"), [("raid_back", 95), ("raid_out", 217)])
        self.assertEqual(self.legs(20, _phase="wait_movements", _loading=True, _return_eta=TS + 1200),
                         [("raid_back", 20), ("raid_out", 142)])
        self.assertEqual(self.legs(30, _phase="wait_movements", _return_eta=TS + 1800), [("raid_out", 32)])

    def test_last_trip_paused_and_same_island(self):
        self.assertEqual(self.legs(_phase="check_battle", _trips_done=5), [("raid_back", 35)])
        self.assertEqual(self.legs(_phase="send", raid_paused=True), [])
        self.assertEqual(self.legs(_phase="send", _land_route=True), [])
        self.assertEqual(self.legs(30, _phase="wait_movements", _return_eta=TS + 1800, _trips_done=5,
                                   raid_queue=[{"trip": 5400, "name": "Outra", "origin": "Porto"}]), [("raid_out", 33)])

    def test_the_normal_time_wins_over_a_trip_made_with_the_bonus(self):
        self.assertEqual(self.legs(_phase="check_battle", _trips_done=5, _normal_travel=14400), [("raid_back", 35)])
        leg = sea_windows.raid_legs([({"_phase": "send", "_travel_seconds": 3600, "_normal_travel": 7200}, None)], NOW)[0]
        self.assertEqual(leg["seconds"], 7200)


class SeaBase(TestCase):
    def setUp(self):
        self.org = default_organization()
        token = scope.activate(self.org)
        self.addCleanup(scope.deactivate, token)
        prefs = preferences_of(self.org)
        prefs.miracle_rules = {"speed_on_shipments": True, "ship_share": 15, "min_ships": 25, "freighter_share": 50, "min_freighters": 1,
                               "independent_miracles": True, "shipment_miracles": ["Templo de Poseidon"],
                               "troop_miracles": ["Templo de Poseidon"]}
        prefs.save()
        self.node = Node.objects.create(name="n434", transport="https", agent_version="9.9.9", agent_last_seen_at=timezone.now())
        self.account = Account.objects.create(node=self.node, label="Lobby", email="t@example.com", organization=self.org)
        self.ga = GameAccount.objects.create(account=self.account, name="Greed", lobby_account_id=1,
                                             server_id="s78-br", server_language="br", server_number=78)
        self.snap = AccountSnapshot.objects.create(
            account=self.account, game_account=self.ga, base_snapshot={"max_transporters": 200, "max_freighters": 4},
            cities=[city(1, 50, updated_at=ago(hours=1)), city(2, 56, "Mina")])
        clock = patch("django.utils.timezone.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def job(self, code=2, minutes=None, status="queued", **inputs):
        if code == 2:
            inputs = {"from_city": "1", "to_city": "2", "wood": 5000, **inputs}
        return Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=code, status=status,
                                  scheduled_for=None if minutes is None else NOW + timedelta(minutes=minutes),
                                  inputs_json=json.dumps(inputs))

    def raid(self, minutes, phase="check_battle", travel=7200, **inputs):
        return self.job(1008, minutes, "scheduled", target_city_id="9", source_city_id="1", _phase=phase,
                        _travel_seconds=travel, max_trips=5, **inputs)

    def ask(self, job=None, **kw):
        kw = {"kind": "ship", "ships": 30, "seconds": 7200, "free": 150, **kw}
        return sea_windows.decide(job or self.job(status="running"), **kw)

    def names(self, answer):
        return [row["name"] for row in answer["activate"]]


class DecisionTests(SeaBase):
    def test_a_large_shipment_activates(self):
        a = self.ask()
        self.assertEqual((self.names(a), a["reason"]), (["Templo de Poseidon"], "30 barcos saindo"))

    def test_a_small_one_goes_without_it(self):
        a = self.ask(ships=10)
        self.assertEqual((a["activate"], a["state"], a["reason"]), ([], "small", "10 de 30 barcos"))

    def test_the_same_island_saves_nothing(self):
        a = self.ask(seconds=600)
        self.assertEqual((a["activate"], a["state"], a["reason"]), ([], "small", "viagem curta"))
        self.job(minutes=5, wood=15000)               # the ships leaving with it do save
        self.assertTrue(self.ask(seconds=600)["activate"])

    def test_what_leaves_together_counts_together(self):
        self.job(minutes=10, wood=10000)               # 20 ships in ten minutes
        self.job(minutes=60, wood=90000)               # too far away
        self.assertEqual(self.ask(ships=10)["reason"], "30 barcos saindo")
        self.assertEqual(self.ask(ships=10, free=12)["state"], "small")       # only the ships in port can leave

    def test_an_arrival_check_is_not_a_shipment(self):
        self.job(minutes=1, wood=90000, monitor_mode="arrival_check")
        self.assertEqual(self.ask(ships=10)["state"], "small")

    def test_freighters_have_their_own_minimum(self):
        self.assertEqual(self.ask(ships=1, freighters=True)["state"], "small")      # 50% of 4
        self.assertTrue(self.ask(ships=2, freighters=True)["activate"])

    def test_kept_for_the_raids_next_legs(self):
        self.raid(3 * 60 + 2, travel=18000)                 # the way back leaves in 3h35, the way out much later
        self.raid(4 * 60 + 32, travel=18000, target="8")    # another one in 5h05: both fit only a later window
        a = self.ask(ships=30)
        self.assertEqual((a["activate"], a["state"]), ([], "kept"))
        self.assertIn("guardado para o saque, em 3h 35min", a["reason"])

    def test_not_kept_for_raids_that_do_not_use_it(self):
        self.raid(3 * 60 + 2, travel=18000)
        self.raid(4 * 60 + 32, travel=18000, target="8")
        prefs = preferences_of(self.org)
        prefs.miracle_rules = {**prefs.miracle_rules, "troop_miracles": []}
        prefs.save()
        self.assertTrue(self.ask(ships=30)["activate"])

    def test_not_kept_when_the_leg_is_inside_this_window_or_far_away(self):
        self.raid(62, travel=18000)
        self.assertTrue(self.ask()["activate"])
        Job.objects.filter(action_code=1008).update(scheduled_for=NOW + timedelta(hours=9))
        self.assertTrue(self.ask()["activate"])

    def test_raids(self):
        raid = self.raid(0, "send", 7200)
        self.assertEqual(self.ask(raid, kind="raid_out", seconds=7200)["reason"], "ida do saque")
        self.assertEqual(self.ask(raid, kind="raid_out", seconds=600)["state"], "small")
        back = self.ask(raid, kind="raid_back", seconds=7200, sails_at=TS + 1500)
        self.assertEqual((self.names(back), back["reason"]), (["Templo de Poseidon"], "volta do saque"))

    def test_active_regenerating_or_switched_off(self):
        self.snap.cities[0]["miracle_state"].update(duration_text="Ativado por 4h !", activate_state="hidden")
        self.snap.save()
        a = self.ask()
        self.assertEqual((a["activate"], a["state"], a["left"]), ([], "active", 3 * 3600))
        self.snap.cities[0]["miracle_state"]["updated_at"] = ago(hours=5)
        self.snap.save()
        self.assertEqual(self.ask()["state"], "regen")
        self.snap.cities[0]["miracle_state"]["updated_at"] = ago(days=3)
        self.snap.save()
        prefs = preferences_of(self.org)
        prefs.miracle_rules = {**prefs.miracle_rules, "shipment_miracles": []}
        prefs.save()
        self.assertEqual(self.ask()["state"], "off")

    def test_hermes_goes_with_a_large_shipment(self):
        prefs = preferences_of(self.org)
        prefs.miracle_rules = {**prefs.miracle_rules, "shipment_miracles": ["Templo de Poseidon", "Templo de Hermes"]}
        prefs.save()
        self.snap.cities.append(city(3, 60, "Vila", wonder_name="Templo de Hermes (Nível 3/5)"))
        self.snap.save()
        self.assertEqual(self.names(self.ask()), ["Templo de Poseidon", "Templo de Hermes"])
        self.assertEqual(self.ask(ships=5)["activate"], [])


class ModeTests(SeaBase):
    """Coordinated, in the first good departure, or only when asked: each character has its own."""

    def modes(self, **own):
        prefs = preferences_of(self.org)
        prefs.miracle_rules = {**prefs.miracle_rules, "sea_modes": own}
        prefs.save()

    def test_first_departure_never_keeps_it(self):
        self.raid(3 * 60 + 2, travel=18000)
        self.raid(4 * 60 + 32, travel=18000, target="8")
        self.assertEqual(self.ask()["state"], "kept")
        self.modes(**{str(self.ga.pk): "first"})
        self.assertTrue(self.ask()["activate"])
        self.assertEqual(self.ask(ships=5)["state"], "small")
        self.modes(someone="first")
        self.assertEqual(self.ask()["state"], "kept")

    def test_manual_never_activates_anywhere(self):
        from apps.jobs.services.dispatch import build_payload

        self.modes(**{str(self.ga.pk): "manual"})
        raid = self.raid(0, "send")
        for answer in (self.ask(), self.ask(raid, kind="raid_out")):
            self.assertEqual((answer["activate"], answer["state"]), ([], "off"))
        self.assertEqual(build_payload(raid)["miracle_rules"], {"troop_miracles": [], "fleet_miracles": []})
        block = sea_windows.for_panel([self.ga.pk], NOW).block(self.ga, self.account, self.snap, {"transports": [], "military": []})
        self.assertEqual((block["manual"], block["next"]), (True, []))

    def test_the_page_saves_the_choices_of_its_own_characters(self):
        user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(user)
        page = self.client.get("/game/temples/")
        self.assertContains(page, f'"id": "{self.ga.pk}", "name": "Greed", "world": "", "mode": "coordinated"')
        form = {"action": "shipping_rules", "independent_miracles": "1", "shipment_poseidon": "on", "ship_share": 15, "min_ships": 25,
                f"sea_mode_{self.ga.pk}": "manual", "sea_mode_someone": "manual"}
        self.client.post("/game/temples/", form)
        self.assertEqual(preferences_of(self.org).miracle_rules["sea_modes"], {str(self.ga.pk): "manual"})
        self.client.post("/game/temples/", {**form, f"sea_mode_{self.ga.pk}": "coordinated"})
        self.assertEqual(preferences_of(self.org).miracle_rules["sea_modes"], {})


class RecordTests(SeaBase):
    def record(self, **data):
        return sea_windows.record(self.job(status="running"), {"kind": "ship", "seconds": 3600, "normal_seconds": 7200,
                                                               "origin_id": "1", "target_id": "2", "ships": 30, **data})

    def test_activated_and_boosted(self):
        row = self.record(activated=True, state="activated")
        self.assertEqual((row.boosted, row.bonus_until), (True, NOW + timedelta(hours=4)))
        back = self.record(kind="raid_back", activated=True, activated_ago=1800)
        self.assertEqual(back.bonus_until, NOW + timedelta(hours=3, minutes=30))
        self.assertFalse(self.record(seconds=7200).boosted)

    def test_without_the_normal_time_it_comes_from_the_bonus(self):
        self.assertEqual(self.record(normal_seconds=0).normal_seconds, 3600)
        self.snap.cities[0]["miracle_state"].update(duration_text="Ativado por 4h !")
        self.snap.save()
        self.assertEqual(self.record(normal_seconds=0).normal_seconds, 7200)

    def test_only_characters_with_the_temple(self):
        self.snap.cities = [city(2, 56)]
        self.snap.save()
        self.assertIsNone(self.record())

    def test_sums_per_period_and_old_rows(self):
        self.record(activated=True)
        self.record(kind="raid_out", seconds=1800, normal_seconds=3600)
        self.record(seconds=7200)
        SeaDeparture.objects.create(game_account=self.ga, kind="ship", seconds=600, normal_seconds=600, boosted=True, sailed_at=NOW,
                                    bonus_until=NOW + timedelta(hours=4, minutes=-3))        # the same activation
        SeaDeparture.objects.filter(kind="raid_out").update(sailed_at=NOW - timedelta(days=3))
        past = sea_windows.saved_by_period([str(self.ga.pk)], NOW)[str(self.ga.pk)]
        self.assertEqual(past[0], ("24h", "24h", "1h 00min", "1h 00min", "0min", "0min", 1))
        self.assertEqual(past[1][2:], ("1h 30min", "1h 00min", "30min", "0min", 1))
        SeaDeparture.objects.update(sailed_at=NOW - timedelta(days=60))
        self.record(activated=True)
        self.assertEqual(SeaDeparture.objects.count(), 1)

    def test_the_agent_asks_and_records(self):
        job = self.job(status="running")
        headers = {"HTTP_X_AGENT_TOKEN": self.node.new_agent_token, "HTTP_X_AGENT_NODE_ID": str(self.node.pk)}

        def post(path, data, **extra):
            return self.client.post(f"/api/agent/jobs/{job.pk}/{path}/", json.dumps(data), content_type="application/json", **extra)
        self.assertIn(post("sea-decision", {"kind": "ship"}).status_code, (401, 403))
        r = post("sea-decision", {"kind": "ship", "ships": 30, "seconds": 7200, "free": 100}, **headers)
        self.assertEqual((r.status_code, r.json()["activate"][0]["name"]), (200, "Templo de Poseidon"))
        self.assertEqual(post("sea-decision", {"kind": "x"}, **headers).status_code, 400)
        self.assertEqual(post("sea-departure", {"kind": "ship", "seconds": 3600, "normal_seconds": 7200}, **headers).status_code, 201)
        self.assertEqual(SeaDeparture.objects.get().normal_seconds, 7200)


class PanelTests(SeaBase):
    def block(self, moves=None):
        moves = moves or {"transports": [], "military": []}
        return sea_windows.for_panel([self.ga.pk], NOW).block(self.ga, self.account, self.snap, moves)

    def test_only_with_the_temple(self):
        self.assertEqual(self.block()["state"], "ready")
        self.snap.cities = [city(2, 56)]
        self.assertIsNone(self.block())

    def test_the_trips_inside_the_active_window(self):
        self.snap.cities[0]["miracle_state"].update(duration_text="Ativado por 4h !", activate_state="hidden")
        self.job(minutes=30, wood=9000)
        self.raid(62)
        block = self.block()
        self.assertEqual((block["state"], block["until"]), ("active", TS + 3 * 3600))
        self.assertEqual([(t["raid"], t["normal"], t["fast"]) for t in block["next"]],
                         [(False, "2h 00min", "1h 00min"), (True, "2h 00min", "1h 00min")])
        self.assertEqual(block["saves"], "2h 00min")

    def test_the_next_window_starts_after_the_regeneration(self):
        self.snap.cities[0]["miracle_state"].update(activate_state="hidden", updated_at=NOW.isoformat(),
                                                    cooldown_text="Tempo restante de regeneração: 2h 0m")
        self.raid(62)                                      # back in 95 min: before it is ready; out again in 217
        block = self.block()
        self.assertEqual((block["state"], (block["start"] - TS) // 60), ("regen", 217))

    def test_marks_the_ships_that_left_with_it(self):
        sea_windows.record(self.job(status="running"), {
            "kind": "ship", "seconds": 3600, "normal_seconds": 7200, "loading_seconds": 600, "origin_id": "1", "target_id": "2"})
        move = {"event_id": 1, "event_time": TS + 4200, "mission": "transport", "mission_text": "Transportar (em curso)", "is_own": True,
                "origin": {"cityId": 1, "name": "Porto"}, "target": {"cityId": 2, "name": "Mina"}, "cargo": {"wood": 500},
                "fleet": {"transport": 1}}
        moves = account_movements({"captured_at": TS, "time_now": TS, "movement_details": [
            move, {**move, "event_id": 2, "event_time": TS + 9000}]}, ["1", "2"], NOW)
        self.block(moves)
        self.assertEqual([row.get("sea_saved") for row in moves["transports"]], ["1h 00min", None])

    def test_the_panel_page_shows_it(self):
        user = get_user_model().objects.create_user("rodrigo", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(user)
        page = self.client.get("/game/", follow=True)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "gm-sea")
