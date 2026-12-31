"""N-378: every job that loads merchant ships leaves the raids' ships in port."""
import unittest
from unittest import mock

import game_client.client  # noqa: F401 - loads the actions before the service (import order)
from runners.base import BaseRunner
from services import resource_transport


class _State:
    def __init__(self, cid):
        self.city_id = cid
        self.city_name = cid
        self.harbour_occupied = False
        self.port_positions = [1]
        self.island_id = "1"
        self.available_resources = {k: 100000 for k in resource_transport.RESOURCE_ORDER}
        self.free_space = {k: 100000 for k in resource_transport.RESOURCE_ORDER}


class _Session:
    def get(self, *a, **kw):
        return mock.Mock(text="")


class _Client:
    _server_url = "https://x/index.php"
    _action_request = "a"
    session = _Session()


class TransportLeavesRaidShipsTests(unittest.TestCase):
    def plan(self, **kw):
        with mock.patch.object(resource_transport, "change_current_city"), \
             mock.patch.object(resource_transport, "fetch_city_state", side_effect=lambda c, cid: _State(cid)), \
             mock.patch.object(resource_transport, "_parse_free_transporters", return_value=100), \
             mock.patch.object(resource_transport, "_parse_ship_capacity", return_value=500), \
             mock.patch.object(resource_transport, "_parse_transport_times", return_value={}):
            return resource_transport.prepare_transport(_Client(), from_city_id=1, to_city_id=2, requested={"wood": 90000}, **kw)

    def test_held_ships_stay(self):
        plan = self.plan(held_ships=96)
        self.assertEqual(plan.free_transporters, 4)
        self.assertEqual(plan.total_dispatched, 2000)

    def test_loot_shipping_takes_at_most_its_ships(self):
        self.assertEqual(self.plan(max_ships=11).total_dispatched, 5500)

    def test_freighters_are_not_raid_ships(self):
        self.assertEqual(self.plan(held_ships=96, use_freighters=True).free_transporters, 100)

    def test_the_ships_of_a_colony_are_only_for_who_founds_it(self):
        runner = mock.Mock()
        runner.hub.get_ships_held.return_value = dict(held=9, colony=9, raids=0, total=60, reserve=0)
        self.assertEqual(BaseRunner.ships_held(runner, "j", "ga", free=20), 9)
        self.assertEqual(BaseRunner.ships_held(runner, "j", "ga", free=20, for_colony=True), 0)
        # with a raid: 45 for it, 6 for the other routes, 9 for the colony
        runner.hub.get_ships_held.return_value = dict(held=54, colony=9, raids=1, total=60, reserve=6, transporting=0)
        self.assertEqual(BaseRunner.ships_held(runner, "j", "ga", free=60), 54)
        self.assertEqual(BaseRunner.ships_held(runner, "j", "ga", free=60, for_colony=True), 45)

    def test_live_form_limits_transport_even_when_the_previous_raid_still_appears_at_sea(self):
        runner = mock.Mock()
        runner.hub.get_ships_held.return_value = dict(held=0, raids=1, total=210, reserve=21, transporting=0)
        self.assertEqual(BaseRunner.ships_held(runner,"j","ga",free=210),189)
        runner.hub.get_ships_held.return_value.update(total=225, reserve=23, held=194)
        self.assertEqual(BaseRunner.ships_held(runner,"j","ga",free=225),202)
        runner.hub.get_ships_held.return_value.update(transporting=14)
        self.assertEqual(BaseRunner.ships_held(runner,"j","ga",free=211),202)
        runner.hub.get_ships_held.return_value = dict(held=0, raids=0, reserve=0)
        self.assertEqual(BaseRunner.ships_held(runner,"j","ga",free=225),0)
        runner.hub.get_ships_held.side_effect = TimeoutError()
        self.assertEqual(BaseRunner.ships_held(runner,"j","ga",free=225),225)

    def test_merchant_hold_uses_the_form_and_skips_freighters(self):
        guard = mock.Mock(return_value=90)
        self.assertEqual(self.plan(held_ships=guard, use_freighters=True).free_transporters,100)
        guard.assert_not_called()
        self.assertEqual(self.plan(held_ships=guard).free_transporters,10)
        guard.assert_called_once_with(100)


if __name__ == "__main__":
    unittest.main()
