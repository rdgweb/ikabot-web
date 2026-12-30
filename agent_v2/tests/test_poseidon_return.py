import unittest
from unittest.mock import Mock, patch

from runners.miracle_speed import POSEIDON, _raid_attempts
from runners.plunder import RaidCityRunner


class PoseidonReturnTests(unittest.TestCase):
    def setUp(self):
        _raid_attempts.clear()
        self.addCleanup(_raid_attempts.clear)
        clock = patch("time.time", return_value=1800000000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.raid = RaidCityRunner(Mock(), Mock())
        self.client = Mock()
        self.state = dict(wonder_name=POSEIDON, temple_position=5, activate_state="disabled",
                          cooldown_text="Tempo restante de regeneração: 01h 04m")
        self.client.get_temple_miracle_state.return_value = self.state
        self.client.activate_miracle.return_value = dict(self.state, duration_text="Ativado por 04h")
        self.raid._get_client = Mock(return_value=self.client)
        self.raid.hub.get_raid_share.return_value = {"raids": 1, "total": 225}
        self.raid._get_snapshot = Mock(return_value={"cities": [
            {"id": cid, "island_id": 7, "miracle_state": self.state} for cid in (4, 5)]})
        self.raid._get_available_units = Mock(return_value={})
        self.raid._storage_gate = self.raid.interaction_gate = Mock(return_value=None)
        self.raid.interaction_sent = self.raid.log = Mock()
        self.raid._phase_check_battle = Mock()
        self.job = dict(job_id="j", account_id="a", game_account_id="g",
                        miracle_rules={"troop_miracles": [POSEIDON]},
                        inputs=dict(source_city_id="4", target_city_id="17", island_id="22",
                                    units={"305": 24, "308": 40}, transporters=100))
        self.move = dict(is_own=True, mission="plunder", origin={"cityId": 4}, target={"cityId": 17},
                         is_returning=False, event_time=self.clock.return_value + 11353)
        self.client.fetch_military_advisor.return_value = {"movement_details": [self.move]}

    def send(self, travel=11353, sea=True):
        def plunder(**kwargs):
            if sea:
                kwargs["before_sea_raid"]()
            return {"travel_seconds": travel, "transporters": 100}
        self.client.plunder_land.side_effect = plunder
        result = self.raid.execute(self.job)
        self.job["inputs"] = result.reschedule_inputs
        self.clock.return_value += result.reschedule_seconds
        self.client.get_temple_miracle_state.return_value = dict(self.state, activate_state="enabled",
                                                                cooldown_text="")
        return result

    def test_guepardo_single_send_and_battle_at_original_time(self):
        self.assertEqual(self.send().reschedule_seconds, 11353 - 120)
        self.client.activate_miracle.assert_not_called()
        result = self.raid.execute(self.job)
        self.client.activate_miracle.assert_called_once_with(4, 5)
        saved = self.raid.hub.update_snapshot.call_args.args[1]["cities"]
        self.assertEqual([city["miracle_state"]["last_status"] for city in saved],
                         ["activated_return", "activated_elsewhere"])
        self.assertEqual(result.reschedule_seconds, 240)
        self.job["inputs"].update(result.reschedule_inputs)
        self.clock.return_value += 240
        self.raid.execute(self.job)
        self.raid._phase_check_battle.assert_called_once()
        self.client.plunder_land.assert_called_once()

    def test_returning_unrelated_cancelled_ambiguous_or_late(self):
        self.send()
        for moves in ([], [dict(self.move, is_returning=True)], [dict(self.move, is_own=False)],
                      [dict(self.move, origin={"cityId": 6})], [dict(self.move, mission="blockade")],
                      [dict(self.move, target={"cityId": 9})], [self.move, self.move],
                      [dict(self.move, event_time=self.clock.return_value)]):
            self.client.fetch_military_advisor.return_value = {"movement_details": moves}
            self.assertEqual(self.raid.execute(self.job).reschedule_inputs["_poseidon_eta"], 0)
        self.client.activate_miracle.assert_not_called()

    def test_the_hub_decides_the_way_out_and_records_it(self):
        self.state["activate_state"] = "enabled"
        for activate, state, times in (([], "kept", 0), ([{"name": POSEIDON}], "ready", 1)):
            _raid_attempts.clear()
            self.raid.hub.sea_decision.return_value = {"activate": activate, "state": state, "left": 900, "reason": "r"}

            def plunder(**kwargs):
                kwargs["before_sea_raid"](11353)
                return {"travel_seconds": 5677 if times else 11353, "transporters": 100}
            self.client.plunder_land.side_effect = plunder
            result = self.raid.execute({**self.job, "inputs": dict(self.job["inputs"])})
            self.assertEqual(self.client.activate_miracle.call_count, times)
            self.assertEqual(result.reschedule_inputs["_normal_travel"], 11353)
            sent = self.raid.hub.sea_departure.call_args.args[1]
            self.assertEqual((sent["kind"], sent["activated"], sent["normal_seconds"]), ("raid_out", bool(times), 11353))

    def test_the_hub_keeps_the_way_back_for_the_loading(self):
        self.send()
        self.raid.hub.sea_decision.return_value = {"activate": [], "state": "kept", "left": 900, "reason": "r"}
        self.raid.execute(self.job)
        self.client.activate_miracle.assert_not_called()

    def test_check_live_temple_and_rules(self):
        self.send()
        self.client.get_temple_miracle_state.return_value = self.state
        self.raid.execute(self.job)
        self.client.get_temple_miracle_state.return_value = dict(self.state, activate_state="enabled",
                                                                duration_text="Ativado por 03h")
        self.raid.execute(self.job)
        self.job["miracle_rules"]["troop_miracles"] = ["Templo de Hermes"]
        self.raid.execute(self.job)
        self.assertEqual(self.client.fetch_military_advisor.call_count, 2)
        self.client.activate_miracle.assert_not_called()

    def test_advisor_failure_or_late_job_never_replays_attack(self):
        self.send()
        self.client.fetch_military_advisor.side_effect = TimeoutError()
        self.assertEqual(self.raid.execute(self.job).reschedule_seconds, 240)
        self.clock.return_value += 300
        self.raid.execute(self.job)
        self.raid._phase_check_battle.assert_called_once()
        self.client.plunder_land.assert_called_once()
        self.client.activate_miracle.assert_not_called()

    def test_regeneration_too_long(self):
        self.assertEqual(self.send(600).reschedule_seconds, 720)

    def test_regeneration_finishes_within_last_two_minutes(self):
        self.assertEqual(self.send(3900).reschedule_seconds, 3840)

    def test_already_activated_at_departure(self):
        self.state.update(activate_state="enabled", cooldown_text="")
        self.assertEqual(self.send().reschedule_seconds, 11353 + 120)
        self.client.activate_miracle.assert_called_once()

    def test_no_fallback_to_previous_travel(self):
        self.job["inputs"]["_travel_seconds"] = 20000
        self.assertEqual(self.send(0).reschedule_inputs["_poseidon_eta"], 0)

    def test_no_land_attempt(self):
        self.assertEqual(self.send(sea=False).reschedule_seconds, 11353 + 120)

    def test_static_duration_is_not_countdown(self):
        self.state["cooldown_text"] = "Regeneração: 1h"
        self.assertEqual(self.send().reschedule_seconds, 11353 + 120)
