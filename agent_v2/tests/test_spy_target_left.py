"""N-404: a target that is no longer on its island ends the spy job at once, instead of eight empty tries."""
import unittest

from runners.spy import SpyRunner

TARGET = {"id": "24921", "name": "BOA VIAGEM", "owner_id": "102827", "state": "inactive"}
OTHER = {"id": "77", "name": "Polis", "owner_id": "5", "state": "noob"}


class SafehouseRead(Exception):
    """The job went on to the safehouse, that is, the target was accepted."""


class FakeHub:
    def __init__(self):
        self.logs, self.refreshed, self.parent = [], [], []

    def report_log(self, job_id, level, msg):
        self.logs.append((level, msg))

    def refresh_island(self, ga_id, island):
        self.refreshed.append(island)

    def get_missions_covered(self, **kwargs):
        return []

    def notify_parent(self, root, data):
        self.parent.append((root, data))


class FakeClient:
    def __init__(self, island):
        self.island = island

    def fetch_island_by_id(self, island_id):
        if isinstance(self.island, Exception):
            raise self.island
        return self.island

    def get_safehouse_state(self, city_id, position=19):
        raise SafehouseRead()


def run(island):
    runner = SpyRunner.__new__(SpyRunner)
    runner.hub = FakeHub()
    runner.saved = 0
    runner.resolve_credentials = lambda *a, **k: {"server": "s1"}
    runner.get_or_login_game_client = lambda *a, **k: FakeClient(island)
    runner._resolve_safehouse_position = lambda *a, **k: 19
    runner._save_reports = lambda *a, **k: None

    def save(*args):
        runner.saved += 1

    runner.save_game_client = save
    result = runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "ga", "inputs": {
        "city_id": "98016", "target_city_id": "24921", "island_id": "1090", "target_owner": "LokatoR_",
        "target_city_name": "BOA VIAGEM", "target_owner_id": "102827", "mission_id": "5,6", "__root_job_id": "root"}})
    return result, runner


def went_on(runner):
    return any("Lendo safehouse" in msg for _, msg in runner.hub.logs)


class TargetLeftTests(unittest.TestCase):
    def test_a_city_that_is_gone_ends_the_job_without_error_and_frees_the_campaign(self):
        result, runner = run({"island_id": "1090", "cities": [OTHER]})
        self.assertTrue(result.success)
        self.assertFalse(result.reschedule_seconds)
        self.assertEqual(result.data["aborted"], "target_gone")
        self.assertFalse(went_on(runner))
        self.assertEqual(len(runner.hub.refreshed), 1)
        self.assertEqual(runner.saved, 1)
        root, data = runner.hub.parent[0]
        self.assertEqual((root, data["success"], data["target_city_id"]), ("root", True, "24921"))
        self.assertFalse([m for level, m in runner.hub.logs if level in ("warn", "error")])

    def test_a_city_with_another_owner_is_not_spied(self):
        result, runner = run({"island_id": "1090", "cities": [{**TARGET, "owner_id": "9"}]})
        self.assertEqual(result.data["aborted"], "target_owner_changed")

    def test_a_player_on_vacation_is_not_spied(self):                                 # N-428
        result, runner = run({"island_id": "1090", "cities": [{**TARGET, "state": "vacation"}]})
        self.assertEqual((result.success, result.data["aborted"]), (True, "target_vacation"))
        self.assertFalse(result.reschedule_seconds or went_on(runner))
        self.assertFalse(went_on(runner))

    def test_a_city_still_there_is_spied(self):
        _, runner = run({"island_id": "1090", "cities": [OTHER, TARGET]})
        self.assertTrue(went_on(runner))

    def test_a_failed_or_wrong_reading_never_counts_as_gone(self):
        for island in ({}, {"island_id": "1090", "cities": []}, {"island_id": "2", "cities": [OTHER]}, RuntimeError("proxy")):
            with self.subTest(island=island):
                _, runner = run(island)
                self.assertTrue(went_on(runner))


if __name__ == "__main__":
    unittest.main()
