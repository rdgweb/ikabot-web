"""N-378: raids of one character split the merchant ships, and a trip waits while its loot would not fit at home."""
import unittest

from runners.plunder import RaidCityRunner, _loot_by_resource


class _Hub:
    def __init__(self, raids=1, **extra):
        self.raids = raids
        self.extra = extra
        self.spawned = []

    def get_raid_share(self, job_id):
        if self.raids is None:
            raise RuntimeError("404")
        if self.raids == "old":
            return {"raids": 2}                      # an older hub: the agent works the split out itself
        return dict({"raids": self.raids}, **self.extra)

    def spawn_job(self, parent, **kw):
        self.spawned.append(kw)
        return {}

    def get_latest_spy_intel(self, **kw):
        return {"resources": {"wood": 300000, "wine": 0, "marble": 100000}}


def _runner(hub):
    r = RaidCityRunner.__new__(RaidCityRunner)
    r.hub = hub
    r.logs = []
    r.log = lambda jid, level, msg: r.logs.append(msg)
    return r


def _snap(max_ships=215, freighters=0, wood=10000, wood_cap=200000):
    return {"base_snapshot": {"max_transporters": max_ships, "free_transporters": max_ships, "free_freighters": freighters},
            "cities": [{"id": 98022, "current_resources": {"resource": wood, "1": 0, "2": 0, "3": 0, "4": 0},
                        "max_resources": {"resource": wood_cap, "1": wood_cap, "2": wood_cap, "3": wood_cap, "4": wood_cap}},
                       {"id": 98023}]}


class _Client:
    _server_url = ""
    _action_request = ""

    def _request(self, *a, **kw):
        raise RuntimeError("offline")       # the last reading is used


class ShipShareTests(unittest.TestCase):
    def test_plan_preserves_reserves_and_other_targets(self):
        r = _runner(_Hub(raids=2, share=96, reserve=22, total=215, held_by_others=96))
        self.assertEqual(r._ship_plan("j", _snap(), {})[:3], (96, 118, 1))
        r = _runner(_Hub(share=210, reserve=0, total=210))
        self.assertEqual(r._ship_plan("j", _snap(210, 6), {})[:3], (189, 21, 1))

    def test_unconfirmed_quota_or_other_reservations_wait(self):
        for raids in (None, "old"):
            self.assertIsNone(_runner(_Hub(raids=raids))._ship_plan("j", _snap(), {}))

    def test_fleet_limit_preserves_other_shares_and_troop_minimum(self):
        r = _runner(_Hub(raids=2, total=225, share=101, reserve=23, held_by_others=101))
        self.assertEqual(r._ship_plan("j", _snap(), {308:40, 305:24})[:3], (101, 124, 21))
        self.assertIsNone(r._ship_plan("j", _snap(), {308:40, 305:24}, requested=8))

    def run_trip(self, free, stock=300000, cached=8, after_temple=None, *, state=None,
                 capacity=500, resources_at=None, **policy):
        from unittest.mock import Mock, patch
        from tests.test_plunder_request import _FakeClient, _FORM, PlunderLandAction
        client = _FakeClient()
        def screen(n):
            return [["changeView", ["plunder", _FORM + (
                f"<script>new missionController({n}, {capacity}, 600, 1)</script>" if n is not None else "")]]]
        client._replies[1] = screen(free)
        if after_temple is not None:
            client._replies[2:2] = [client._replies[0], screen(after_temple)]
        client.plunder_land = PlunderLandAction(client).execute
        hub = _Hub(total=225, share=202, reserve=23)
        hub.extra.update(policy)
        hub.get_latest_spy_intel = lambda **kw: {"resources":{"wood":stock}, "resources_at":resources_at}
        hub.patch_snapshot_ships = Mock()
        r = _runner(hub)
        snap = _snap(225)
        snap["base_snapshot"]["free_transporters"] = cached
        r._get_snapshot = Mock(return_value=snap)
        r._get_available_units = Mock(return_value={308:40, 305:24})
        r._storage_gate = r.interaction_gate = Mock(return_value=None)
        r.interaction_sent = Mock()
        r._get_client = Mock(return_value=client)
        inputs = dict(target_city_id="23966", source_city_id="98022", island_id="2435",
                      units={"308":40, "305":24}, _trips_done=2, raid_position=1)
        inputs.update(state or {})
        with patch("services.resource_transport.change_current_city"), patch(
                "runners.miracle_speed.before_attack", return_value=after_temple is not None) as miracle:
            result = r._phase_send("job", "ga", "a", inputs, miracles={"troop_miracles":["Templo de Poseidon"]})
        if r.interaction_sent.called:
            self.assertEqual(result.reschedule_inputs["_merchant_capacity"], capacity)
        else:
            hub.patch_snapshot_ships.assert_not_called()
            self.assertEqual(result.reschedule_inputs["_phase"], "send")
            self.assertEqual(result.reschedule_inputs["_trips_done"], 2)
            if after_temple is None:
                miracle.assert_not_called()
        return [data["transporter"] for _, data, _ in client.calls if "transporter" in data]

    def test_botswana_full_trip_overrides_obsolete_balance_and_floor(self):
        state = dict(_raid_load=dict(city="23966", full=True, amount=18180, at=100),
                     min_resources_to_continue=5000, _looted_total=300000)
        policy = dict(total=202, share=168, reserve=34, departure_percent=80, state=state)
        self.assertEqual(self.run_trip(162, **policy), [])  # 128 usable, minimum 135
        self.assertEqual(self.run_trip(169, **policy), [135])
        self.assertEqual(self.run_trip(202, **policy), [168])
        self.assertEqual(self.run_trip(202, after_temple=162, **policy), [])

    def test_full_load_respects_manual_limit_other_raids_and_new_intel(self):
        state = dict(_raid_load=dict(city="23966", full=True, amount=18180, at=100))
        self.assertEqual(self.run_trip(225, stock=17980, state=state, resources_at=99), [202])
        self.assertEqual(self.run_trip(225, stock=17980, state=state, resources_at=101), [36])
        self.assertEqual(self.run_trip(225, stock=17980, state=state, raids=2, held_by_others=101), [101])
        self.assertEqual(self.run_trip(225, stock=17980, state=dict(state, transporters=70)), [70])
        state["_raid_load"]["city"] = "other"
        self.assertEqual(self.run_trip(225, stock=17980, state=state), [36])

    def test_upgraded_form_and_old_jobs(self):
        self.assertEqual(self.run_trip(225, stock=52000, capacity=520), [100])
        old = dict(_last_loot={"crystal":18180}, _transporters_sent=36)
        self.assertEqual(self.run_trip(225, stock=17980, state=old), [202])

    def test_current_form_overrides_stale_snapshot_and_rounds_up(self):
        for free in (None, 0, 8, 11, 204):
            self.assertEqual(self.run_trip(free, cached=225), [])
        self.assertEqual(self.run_trip(205), [182])
        self.assertEqual(self.run_trip(225, cached=0), [202])

    def test_small_final_load_still_needs_room_for_troops(self):
        self.assertEqual(self.run_trip(44, stock=4000), [21])
        self.assertEqual(self.run_trip(43, stock=4000), [])
        self.assertEqual(self.run_trip(123, stock=50000), [100])
        self.assertEqual(self.run_trip(122, stock=50000), [])

    def test_recheck_after_visiting_temple(self):
        self.assertEqual(self.run_trip(225, after_temple=204), [])
        self.assertEqual(self.run_trip(205, after_temple=225), [202])

    def test_distribution_already_at_sea_and_live_limit(self):
        self.assertEqual(self.run_trip(196, transporting=29), [196])
        self.assertEqual(self.run_trip(186, total=210, share=189, reserve=21, transporting=24), [186])
        self.assertEqual(self.run_trip(130, total=210, share=189, reserve=21, transporting=80), [])
        self.assertEqual(self.run_trip(225, transporting=29, after_temple=181), [])
        self.assertEqual(self.run_trip(225, transporting=29), [202])

    def test_custom_departure_and_distribution(self):
        self.assertEqual(self.run_trip(184, departure_percent=80), [])
        self.assertEqual(self.run_trip(185, departure_percent=80), [162])
        self.assertEqual(self.run_trip(225, distribution_percent=0, share=225, reserve=0), [225])
        self.assertEqual(self.run_trip(224, departure_percent=100), [])
        self.assertEqual(self.run_trip(225, departure_percent=100), [202])

    def test_no_credit_for_other_raids(self):
        p = _runner(_Hub(raids=2, total=225, share=101, reserve=23, held_by_others=0,
                         other_ships_out=101, transporting=23))._ship_plan("j", _snap(), {})
        self.assertEqual(p.available(124), 101)
        self.assertEqual(p.available(100), 100)


class TransshipTests(unittest.TestCase):
    def snap(self, freighters=0):
        snap = _snap(freighters=freighters)
        snap["cities"] = [
            {"id": 98022, "name": "Reidan"},
            {"id": 1, "name": "A", "current_resources": {"resource": 0, "1": 0, "2": 0, "3": 0, "4": 0},
             "max_resources": {"resource": 100000, "1": 100000, "2": 100000, "3": 100000, "4": 100000}},
            {"id": 2, "name": "B", "current_resources": {"resource": 60000, "1": 0, "2": 0, "3": 0, "4": 0},
             "max_resources": {"resource": 100000, "1": 100000, "2": 100000, "3": 100000, "4": 100000}}]
        return snap

    def test_the_loot_goes_on_by_room_with_the_kept_ships(self):
        hub = _Hub(raids=2, share=96, reserve=22, total=215)
        sent = _runner(hub)._transship("j", "ga", self.snap(), "98022", {"_last_loot": {"wood": 30000, "marble": 4000}})
        routes = {s["inputs"]["to_city"]: s["inputs"] for s in hub.spawned}
        self.assertEqual(routes["1"]["wood"], 22500)            # room 90 000 of 120 000
        self.assertEqual(routes["2"]["wood"], 7500)             # room 30 000
        self.assertEqual(routes["1"]["max_ships"], 11)          # the 22 kept ships, between the two routes
        self.assertFalse(routes["1"]["use_freighters"])
        self.assertEqual(sent["wood"], 30000)

    def test_big_loads_by_freighter(self):
        hub = _Hub(raids=2, share=107, reserve=0, total=215)
        _runner(hub)._transship("j", "ga", self.snap(freighters=2), "98022", {"_last_loot": {"wood": 80000}})
        big = [s["inputs"] for s in hub.spawned if s["inputs"]["to_city"] == "1"][0]
        self.assertTrue(big["use_freighters"])
        self.assertEqual(big["max_ships"], 0)

    def test_nothing_brought_nothing_sent(self):
        hub = _Hub()
        self.assertEqual(_runner(hub)._transship("j", "ga", self.snap(), "98022", {}), {})
        self.assertEqual(hub.spawned, [])


class StorageGateTests(unittest.TestCase):
    def gate(self, hub, snap, inputs, ships=200):
        return _runner(hub)._storage_gate("j", "ga", _Client(), snap, "98022", "1", ships, inputs)

    def test_room_for_the_loot_goes_now(self):
        self.assertIsNone(self.gate(_Hub(), _snap(wood=10000), {"_last_loot": {"wood": 60000}}))

    def test_full_repeat_checks_storage_for_the_new_share_and_workshop_level(self):
        snap = _snap(wood=79000)
        snap["base_snapshot"]["unit_improvements"] = {"201": {"capacity": 1}}
        waiting = _runner(_Hub())._storage_gate("j", "ga", _Client(), snap, "98022", "1", 200,
                                                {"_last_loot": {"wood": 18180}}, full_load=True)
        self.assertEqual(waiting.reschedule_inputs["_storage_waits"], 1)

    def test_near_full_waits_without_a_distribution(self):
        hub = _Hub()
        res = self.gate(hub, _snap(wood=150000), {"_last_loot": {"wood": 60000}})
        self.assertEqual(res.reschedule_inputs["_storage_waits"], 1)
        self.assertEqual(hub.spawned, [])

    def test_what_is_being_shipped_on_counts_as_gone(self):
        r = _runner(_Hub())
        self.assertIsNone(r._storage_gate("j", "ga", _Client(), _snap(wood=150000), "98022", "1", 200,
                                          {"_last_loot": {"wood": 60000}}, outgoing={"wood": 60000}))

    def test_after_the_waits_the_trip_goes_anyway(self):
        self.assertIsNone(self.gate(_Hub(), _snap(wood=190000), {"_last_loot": {"wood": 60000}, "_storage_waits": 8}))

    def test_first_trip_uses_the_spied_stock(self):
        hub = _Hub()
        self.assertIsNotNone(self.gate(hub, _snap(wood=120000), {}))

    def test_loot_names_from_the_battle_report(self):
        self.assertEqual(_loot_by_resource({"wood": 10, "glass": 5, "Ouro": 3}), {"wood": 10, "crystal": 5})


if __name__ == "__main__":
    unittest.main()


class NoShipsTests(unittest.TestCase):
    def test_waits_for_the_first_ships_back_without_an_error(self):
        import time
        hub = _Hub()
        now = int(time.time())
        hub.get_military_movements = lambda ga: {"movements": {"movement_details": [
            {"is_own": True, "is_returning": True, "event_time": now + 3600},
            {"is_own": True, "is_returning": True, "event_time": now + 7200},
            {"is_own": False, "is_returning": True, "event_time": now + 600}]}}
        runner = _runner(hub)
        res = runner._wait_for_ships("j", "ga", {"target_city_id": "23966"}, "98025")
        self.assertTrue(res.success)
        self.assertNotIn("nova tentativa às", " ".join(runner.logs))
        self.assertTrue(3600 <= res.reschedule_seconds <= 3600 + 5 * 60 + 1)
        self.assertEqual(res.reschedule_inputs["_source_city_id"], "98025")

    def test_without_a_reading_looks_again_in_half_an_hour(self):
        hub = _Hub()
        hub.get_military_movements = lambda ga: {}
        self.assertEqual(_runner(hub)._wait_for_ships("j", "ga", {}, "1").reschedule_seconds, 30 * 60)
