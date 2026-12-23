"""N-407: the surplus gathered at the city with a Black Market, found in the last reading at each check."""

import unittest

from runners.military import TrainUnitsRunner


class _Hub:
    def __init__(self, cities, by_city=()):
        self.snapshot = {"cities": cities, "military": {"by_city": list(by_city)}}
        self.spawned = []

    def get_snapshot(self, **_):
        return self.snapshot

    def get_troop_reservations(self, *_):
        return {}

    def spawn_job(self, jid, action_code, inputs):
        self.spawned.append((action_code, inputs))

    def report_log(self, *_, **__):
        pass


def city(cid, *buildings):
    return {"id": cid, "buildings": [{"building": b} for b in buildings]}


def gather(hub, surplus):
    runner = object.__new__(TrainUnitsRunner)
    runner.hub = hub
    runner.log = lambda *a, **k: None
    runner._handle_surplus("j", {"surplus_mode": "gather", "consolidate_city_id": "black_market"}, surplus,
                           {1: {}, 2: {}, 3: {}}, {}, {1: "A", 2: "B", 3: "C"}, {}, "ga")
    return [i["to_city_id"] for code, i in hub.spawned if code == 1202]


class BlackMarketCityTests(unittest.TestCase):
    def test_goes_to_the_city_with_the_black_market(self):
        self.assertEqual(gather(_Hub([city(1), city(2, "blackMarket"), city(3)]), {1: {"303": 5}}), [2])

    def test_with_two_the_one_with_the_largest_army(self):
        hub = _Hub([city(2, "blackMarket"), city(3, "blackMarket")],
                   [{"city_id": 2, "troops": {"x": 1}}, {"city_id": 3, "troops": {"x": 9}}])
        self.assertEqual(gather(hub, {1: {"303": 5}}), [3])

    def test_without_one_nothing_moves(self):
        self.assertEqual(gather(_Hub([city(1), city(2)]), {1: {"303": 5}}), [])


if __name__ == "__main__":
    unittest.main()
