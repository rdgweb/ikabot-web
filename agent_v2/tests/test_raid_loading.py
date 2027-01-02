import unittest
from unittest.mock import Mock, patch

from runners.miracle_speed import POSEIDON, _raid_attempts
from runners.plunder import RaidCityRunner


class LoadingTests(unittest.TestCase):
    def test_pause_and_skip_never_send_another_trip(self):
        inputs = dict(target_city_id="1", island_id="2", raid_position=1, raid_queue=[{"city":"3"}],
                      raid_paused=True)
        job = {"job_id":"job", "inputs":inputs}
        self.assertEqual(self.r.execute(job).reschedule_seconds, 120)
        held = self.r._next_target("job", inputs).reschedule_inputs
        job["inputs"] = {**held, "raid_paused":False}
        self.assertEqual(self.r.execute(job).reschedule_inputs, {"_advance_raid":True})
        self.r._get_client.assert_not_called()
        self.assertTrue(self.r._next_target("job", {**inputs, "_missing_report":True}).success)     # N-473: the queue goes on

    def setUp(self):
        clock = patch("time.time", return_value=1797822000)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        _raid_attempts.clear()
        self.addCleanup(_raid_attempts.clear)
        self.client = Mock()
        self.r = RaidCityRunner(Mock(), Mock())
        self.r._get_client = Mock(return_value=self.client)
        self.r.log = Mock()
        self.r._transship = Mock()
        self.state = dict(temple_position=2, wonder_name=POSEIDON, activate_state="enabled")
        self.r._get_snapshot = Mock(return_value={"cities":[{"id":98022,"miracle_state":self.state}]})
        self.client.get_temple_miracle_state.return_value = self.state
        self.client.activate_miracle.return_value = dict(self.state, activate_state="hidden")
        self.m = dict(mission="plunder", mission_text="Roubar (A carregar)", mission_key=7,
                      is_returning=True,is_own=True,event_id=7050829,event_time=1797823777,
                      origin={"cityId":98022},target={"cityId":23966})
        self.advisor = {"movement_details":[self.m]}
        self.client.fetch_military_advisor.return_value = self.advisor
        self.report = dict(combat_id=558436, total_loot=91177, loot={"wood":91177})
        self.r._find_latest_combat_report = Mock(return_value=self.report)
        self.job = dict(job_id="j", game_account_id="g",account_id="a",miracle_rules={"troop_miracles":[POSEIDON]},
                        inputs=dict(_phase="check_battle", _travel_seconds=7915, _transporters_sent=185,
                                    _source_city_id="98022", target_city_id="23966", island_id="9", max_trips=50))

    def step(self):
        result = self.r.execute(self.job)
        self.job["inputs"].update(result.reschedule_inputs or {})
        self.now.return_value += result.reschedule_seconds or 0
        return result

    def test_battle_loading_sailing_home_then_distribution_before_next_trip(self):
        self.advisor["has_active_battle"] = True
        self.assertEqual(self.step().reschedule_seconds, 900)
        self.client.activate_miracle.assert_not_called()
        self.advisor["has_active_battle"] = False
        self.assertEqual(self.step().reschedule_seconds, 907)
        self.client.activate_miracle.assert_called_once_with(98022,2)
        self.m.update(mission_text="Roubar (Voltar)",event_time=self.now.return_value+7915)
        self.assertEqual(self.step().reschedule_seconds, 8215)
        self.r._transship.assert_not_called()
        self.advisor["movement_details"] = []
        self.assertEqual(self.step().reschedule_inputs["_phase"], "send")
        self.r._transship.assert_called_once()
        self.client.plunder_land.assert_not_called()
        self.client.activate_miracle.assert_called_once()

    def test_full_threshold_uses_departure_capacity_not_departure_percent(self):
        self.job["inputs"].update(_merchant_capacity=520, _transporters_sent=100)
        self.report.update(total_loot=46800, loot={"wood":46800})
        state = self.step().reschedule_inputs
        self.assertTrue(state["_raid_load"]["full"])
        self.assertFalse(state["_finish_target"])

    def test_partial_with_upgraded_merchants_ends_after_return(self):
        self.job["inputs"].update(_merchant_capacity=520, _transporters_sent=100)
        self.report.update(total_loot=46799, loot={"wood":46799})
        state = self.step().reschedule_inputs
        self.assertFalse(state["_raid_load"]["full"])
        self.assertTrue(state["_finish_target"])

    def test_ready_before_loading_ends_and_rules_can_change(self):
        self.client.get_temple_miracle_state.return_value = dict(
            self.state, activate_state="disabled", cooldown_text="Tempo restante de regeneração: 12m")
        self.assertEqual(self.step().reschedule_seconds, 1657)
        self.client.get_temple_miracle_state.return_value = self.state
        self.job["miracle_rules"] = {}
        self.step()
        self.client.activate_miracle.assert_not_called()

    def test_retry_when_regenerated_only_while_loading(self):
        self.client.get_temple_miracle_state.return_value = dict(
            self.state, activate_state="disabled", cooldown_text="Tempo restante de regeneração: 12m")
        self.step()
        self.client.get_temple_miracle_state.return_value = self.state
        self.step()
        self.client.activate_miracle.assert_called_once()

    def test_final_trip_waits_before_advancing_queue(self):
        self.job["inputs"].update(raid_queue=[{"city":"3"}],max_trips=1)
        self.m.update(mission_text="Roubar (Voltar)")
        self.assertEqual(self.step().reschedule_inputs["_phase"], "wait_movements")
        self.client.activate_miracle.assert_not_called()
        self.advisor["movement_details"] = []
        self.assertEqual(self.step().reschedule_inputs, {"_advance_raid":True})
        self.r._transship.assert_called_once()

    def test_never_spend_on_another_route_or_incomplete_advisor(self):
        self.m.update(target={"cityId":13})
        self.step()
        self.advisor["movement_details"] = [{"cargo":{"wood":500}}]
        self.step()
        self.assertEqual(self.job["inputs"]["_phase"], "wait_movements")
        self.client.activate_miracle.assert_not_called()
        self.r._transship.assert_not_called()

    def test_old_scheduled_send_rechecks_live_return(self):
        self.job["inputs"].update(_phase="send", _trips_done=1, _last_loot={"wood":10000})
        self.m.update(mission_text="Roubar (Voltar)")
        self.assertEqual(self.step().reschedule_seconds, 2077)
        self.client.plunder_land.assert_not_called()
        self.r._transship.assert_not_called()
        self.r.hub.update_military_movements.assert_called_once()
