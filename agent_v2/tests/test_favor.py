"""N-457: Trocar Favor, with the Recompensas tab the game sent on 31/12/2026."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from game_client.actions.favor_rewards import FavorRewardsAction, prize_key
from game_client.exceptions import ActionError
from runners.favor import TradeFavorRunner, next_run_seconds, receiver, rewards_for_snapshot

FIX = Path(__file__).parent / "fixtures"


def page(name):
    return json.loads((FIX / f"favor_rewards_{name}.json").read_text(encoding="utf-8"))


def parse(name):
    return FavorRewardsAction(SimpleNamespace(_action_request="old")).parse(page(name))


class ReadTests(unittest.TestCase):
    def test_the_whole_list_with_cost_and_amount(self):
        state = parse("wine")
        self.assertEqual((state["favor"], len(state["prizes"]), state["city_id"]), (1100, 23, "1"))
        self.assertEqual({k: state["prizes"]["gold"][k] for k in ("id", "cost", "amount", "blocked")},
                         {"id": 19, "cost": 250, "amount": 50000, "blocked": ""})
        self.assertEqual((state["prizes"]["bless_pan"]["id"], state["prizes"]["unit_steamgiant"]["amount"]), (810, 5))
        self.assertEqual(state["stock"], {"wood": 1000, "wine": 100, "marble": 200, "crystal": 300, "sulfur": 400})

    def test_why_a_button_is_off(self):
        wine, marble = parse("wine")["prizes"], parse("marble")["prizes"]
        self.assertEqual((wine["boost_wine"]["blocked"], wine["boost_marble"]["blocked"]), ("", "city"))
        self.assertEqual((marble["boost_wine"]["blocked"], marble["boost_marble"]["blocked"]), ("city", ""))
        self.assertEqual(wine["gold_income"]["blocked"], "recharging")       # short of favor and recharging: the time counts
        self.assertEqual(wine["gold_income"]["wait"] // 86400, 6)

    def test_a_new_kind_of_prize_is_left_alone(self):
        self.assertEqual((prize_key("itemIcon small somethingNew"), prize_key("icon40 slinger")), ("", "unit_slinger"))

    def test_another_screen_is_an_error_not_an_empty_list(self):
        with self.assertRaises(ActionError):
            FavorRewardsAction(SimpleNamespace(_action_request="")).parse([["updateTemplateData", {}]])

    def test_the_hub_gets_the_return_date_and_not_the_city_block(self):
        prizes = {p["key"]: p for p in rewards_for_snapshot(parse("wine"))["prizes"]}
        self.assertTrue(prizes["gold_income"]["ready_at"])
        self.assertEqual(prizes["boost_marble"]["ready_at"], "")


CITIES = [
    {"id": 1, "name": "Vinha", "tradegood": 1, "is_capital": True, "current_resources": {"resource": 50, "2": 900, "1": 10}, "max_resources": {"resource": 90000, "1": 90000, "2": 90000}},
    {"id": 2, "name": "Pedreira", "tradegood": 2, "current_resources": {"resource": 99, "2": 100, "1": 5}, "max_resources": {"resource": 90000, "1": 90000, "2": 90000}},
]


class Game:
    """The tab, by city; a trade takes the favor, starts the recharge and brings the goods."""
    def __init__(self, favor=1100, confirms=True):
        self.favor, self.confirms, self.sent, self.reads, self.done = favor, confirms, [], [], set()
        self.shrine_reads, self.stock = 0, {}

    def get_favor_rewards(self, city_id):
        self.reads.append(city_id)
        state = parse("wine" if city_id == 1 else "marble")
        state["favor"] = self.favor
        for key, prize in state["prizes"].items():
            if key in self.done:
                prize.update(blocked="recharging", wait=7 * 86400)
            if key in state["stock"]:
                state["stock"][key] += self.stock.get((city_id, key), 0)
        return state

    def redeem_favor_reward(self, city_id, reward_id):
        key, prize = next((k, p) for k, p in parse("wine")["prizes"].items() if p["id"] == reward_id)
        self.sent.append((city_id, key))
        if self.confirms:
            self.favor -= prize["cost"]
            self.done.add(key)
            self.stock[(city_id, key)] = prize["amount"]

    def get_shrine_state(self, city_id, position):
        self.shrine_reads += 1
        return {"gods": {2: {"progress": 1000, "grace_seconds": 5}, 3: {"progress": 1000, "grace_seconds": 5}}}


class Hub:
    temporary: list = []

    def __init__(self, cities, lacking=None):
        self.snapshot = {"base_snapshot": {"other": 1}, "cities": cities, "military": {}}
        self.lack, self.saved = lacking or {}, None

    def get_snapshot(self, **_):
        return self.snapshot

    def get_construction_reservations(self, **_):
        return {"reservations": {}, "lacking": self.lack, "temporary": self.temporary}

    def update_snapshot(self, account_id, data, game_account_id=None):
        self.saved = data


def run(game, cities=CITIES, lacking=None, **inputs):
    runner = TradeFavorRunner.__new__(TradeFavorRunner)
    runner.hub, logs = Hub(json.loads(json.dumps(cities)), lacking), []
    runner.log = lambda jid, level, message: logs.append((level, message))
    runner.resolve_credentials = lambda *a, **k: {"email": "x"}
    runner.get_or_login_game_client = lambda *a, **k: game
    runner.save_game_client = lambda *a, **k: None
    with patch("runners.favor.time.sleep"):
        result = runner.execute({"job_id": "j", "account_id": "a", "game_account_id": "g",
                                 "inputs": {"favor_ceiling": 2200, "lacking_first": True, **inputs}})
    return result, logs, runner.hub


class TradeTests(unittest.TestCase):
    def test_in_order_each_prize_once(self):
        game = Game()
        result, logs, hub = run(game, prefer="gold,wood,bless_pan")
        self.assertEqual([k for _c, k in game.sent], ["gold", "wood", "bless_pan"])
        self.assertEqual((game.favor, result.data["favor"], len(result.data["trades"])), (130, 130, 3))
        self.assertEqual((hub.saved["base_snapshot"]["current_favor"], hub.saved["base_snapshot"]["other"]), (130, 1))

    def test_the_good_goes_to_the_city_that_lacks_it_and_the_arrival_is_checked(self):
        game = Game()
        result, logs, _ = run(game, prefer="bless_pan,marble", lacking={"2": {"marble": 30000}})
        self.assertEqual(game.sent, [(2, "marble"), (2, "bless_pan")])
        self.assertEqual((result.data["trades"][0]["reason"], result.data["trades"][0]["arrived"]), ("lacking", 12000))
        self.assertTrue(any("Pedreira: +12000" in m for _l, m in logs))

    def test_a_production_bonus_is_asked_in_a_city_of_its_good(self):
        game = Game()
        run(game, prefer="boost_marble")
        self.assertEqual(game.sent, [(2, "boost_marble")])

    def test_without_such_a_city_the_bonus_is_skipped(self):
        game = Game()
        run(game, cities=CITIES[:1], prefer="boost_marble,gold")
        self.assertEqual(game.sent, [(1, "gold")])

    def test_what_the_game_does_not_confirm_is_not_sent_again(self):
        game = Game(confirms=False)
        result, logs, _ = run(game, prefer="gold,wood")
        self.assertEqual((len(game.sent), result.data["trades"], result.success), (1, [], True))
        self.assertIn("warn", [level for level, _m in logs])

    def test_a_shrine_never_read_is_read_before_spending(self):
        cities = [{**CITIES[0], "buildings": [{"building": "shrineOfOlympus", "position": 9}]}, CITIES[1]]
        game = Game(favor=420)
        run(game, cities=cities, prefer="gold")
        self.assertEqual((game.shrine_reads, game.sent), (1, []))            # 200 stay for the two gods: 220 do not pay 250
        with patch.object(Game, "get_shrine_state", side_effect=RuntimeError("x")):
            game = Game()
            run(game, cities=cities, prefer="gold")
        self.assertEqual(game.sent, [])

    def test_a_number_of_the_user_is_kept(self):
        game = Game()
        run(game, prefer="gold,wood,wine,marble", favor_reserve=600)
        self.assertEqual((game.favor, [k for _c, k in game.sent]), (730, ["gold", "wood"]))

    def test_a_full_warehouse_gives_the_place_to_the_next(self):
        full = [{**c, "max_resources": {"resource": 5000, "1": 5000, "2": 5000}} for c in CITIES]
        game = Game()
        run(game, cities=full, prefer="wine,gold")
        self.assertEqual([k for _c, k in game.sent], ["gold"])

    def test_a_temporary_colony_receives_nothing(self):
        colony = {"id": 3, "name": "Polis", "tradegood": 2, "current_resources": {"2": 0}}
        for cities, got in (([*CITIES, colony], [(2, "marble"), (2, "boost_marble")]), ([CITIES[0], colony], [(1, "marble")])):
            game = Game()
            with patch.object(Hub, "temporary", ["3"]):
                run(game, cities=cities, prefer="marble,boost_marble")
            self.assertEqual(game.sent, got)

    def test_without_the_hub_no_favor_is_spent(self):
        game = Game()
        with patch.object(Hub, "get_construction_reservations", side_effect=RuntimeError("502")):
            result, logs, _ = run(game, prefer="gold", lacking_first=False)
        self.assertEqual((game.sent, result.success, logs[0][0]), ([], True, "warn"))

    def test_all_recharging_waits_up_to_a_day(self):
        result, _logs, _hub = run(Game(favor=100), prefer="gold_income")
        self.assertEqual(result.reschedule_seconds, 24 * 3600)


class ScheduleTests(unittest.TestCase):
    def test_right_after_the_next_collection(self):
        now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        snapshot = {"base_snapshot": {"daily_login_state": {"updated_at": (now - timedelta(hours=1)).isoformat(), "next_delay_seconds": 4 * 3600}}}
        self.assertTrue(3 * 3600 + 180 <= next_run_seconds(snapshot, now) <= 3 * 3600 + 600)
        self.assertTrue(3.5 * 3600 < next_run_seconds({}, now) < 4.5 * 3600)

    def test_the_receiver_without_need_is_the_one_with_least(self):
        self.assertEqual((receiver("marble", 100, CITIES, {}), receiver("marble", 100, CITIES, {"1": {"marble": 5}})), ("2", "1"))


if __name__ == "__main__":
    unittest.main()
