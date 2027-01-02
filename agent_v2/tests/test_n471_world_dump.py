"""N-471: the world map is read from the town with the highest pirate fortress, when the character has one."""
import unittest
from unittest.mock import Mock, patch

from runners.monitoring import WorldDumpRunner


def town(pk, name, level=0):
    return {"id": pk, "name": name, "buildings": [{"building": "townHall", "level": 30}] + ([{"building": "pirateFortress", "level": level}] if level else [])}


class WorldDumpTownTests(unittest.TestCase):
    def runner(self, *towns):
        runner = WorldDumpRunner.__new__(WorldDumpRunner)
        runner.hub, runner.log, runner.is_network_error = Mock(), Mock(), lambda _exc: False
        runner.hub.get_snapshot.return_value = {"cities": list(towns)}
        return runner

    def go(self, runner, **how):
        with patch("services.resource_transport.open_city", **(how or {"return_value": True})) as opened:
            return runner._open_fortress_town("j", Mock(), "ga"), [c.args[1] for c in opened.call_args_list], runner.log.call_args.args[2]

    def test_the_highest_fortress_is_opened(self):
        self.assertEqual(self.go(self.runner(town(1, "Kasi"), town(2, "Atena", 3), town(3, "Addio", 20))),
                         (20, ["3"], "Lendo de Addio (fortaleza nível 20)"))

    def test_without_a_fortress_it_reads_as_before_and_says_so(self):
        level, opened, said = self.go(self.runner(town(1, "Kasi")))
        self.assertEqual((level, opened), (0, []))
        self.assertIn("sem fortaleza", said)

    def test_a_town_that_does_not_open_does_not_stop_the_map(self):
        for how in ({"return_value": False}, {"side_effect": ValueError("x")}):
            with self.subTest(how=how):
                level, _opened, said = self.go(self.runner(town(3, "Addio", 20)), **how)
                self.assertEqual((level, said), (20, "A cidade da fortaleza não abriu, lendo da cidade que está aberta"))

    def test_nothing_is_said_when_the_towns_did_not_come(self):
        runner = self.runner()
        with patch("services.resource_transport.open_city") as opened:
            self.assertEqual(runner._open_fortress_town("j", Mock(), "ga"), 0)
        opened.assert_not_called()
        runner.log.assert_not_called()

    def test_every_part_of_a_long_map_opens_it_again(self):
        runner = self.runner(town(3, "Addio", 20))
        runner.resolve_credentials = runner.get_or_login_game_client = runner.save_game_client = Mock()
        runner._fetch_batch = Mock(return_value=([], 0, 0))
        with patch("services.resource_transport.open_city", return_value=True) as opened:
            runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "ga",
                            "inputs": {"_dump_id": "d1234567x", "_pending_ids": ["1", "2"], "_total_islands": 52, "_fetched_count": 50}})
        self.assertEqual(opened.call_count, 1)


if __name__ == "__main__":
    unittest.main()
