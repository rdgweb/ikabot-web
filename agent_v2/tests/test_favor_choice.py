"""N-457: which prize the leftover favor buys."""
import unittest

from game_client.actions.favor_rewards import read_block
from runners.favor_choice import city_for, next_trade, reserve_for, shrine_need


def _prize(cost, amount=0, blocked=""):
    return {"cost": cost, "amount": amount, "blocked": blocked}


BIG = {"wood": _prize(120, 10000), "wine": _prize(150, 12000), "marble": _prize(150, 12000), "gold": _prize(250, 50000),
       "bless_pan": _prize(600), "boost_wine": _prize(700, blocked="city")}
SMALL = {**BIG, "wood": _prize(120, 100), "wine": _prize(150, 50)}
ALL = {"favor": 1100, "reserve": 400, "ceiling": 2200}


class NextTradeTests(unittest.TestCase):
    def test_the_first_of_the_order_is_bought_when_the_free_favor_pays_it(self):
        self.assertEqual(next_trade(**ALL, order=["bless_pan", "gold"], prizes=BIG), ("bless_pan", "order"))

    def test_it_saves_for_the_first_instead_of_buying_the_second(self):
        self.assertEqual(next_trade(favor=900, reserve=400, ceiling=2200, order=["bless_pan", "gold"], prizes=BIG), ("", "saving"))

    def test_a_recharging_prize_gives_its_place_to_the_next(self):
        waiting = {**BIG, "bless_pan": _prize(600, blocked="recharging")}
        self.assertEqual(next_trade(**ALL, order=["bless_pan", "gold"], prizes=waiting), ("gold", "order"))

    def test_a_prize_the_account_does_not_have_is_skipped(self):
        self.assertEqual(next_trade(**ALL, order=["unit_gigante", "gold"], prizes=BIG), ("gold", "order"))

    def test_what_lacks_goes_first_only_among_the_chosen(self):
        self.assertEqual(next_trade(**ALL, order=["bless_pan", "wine"], prizes=BIG, lacking={"wine": 30000, "wood": 90000}),
                         ("wine", "lacking"))
        self.assertEqual(next_trade(**ALL, order=["bless_pan"], prizes=BIG, lacking={"wine": 30000}), ("bless_pan", "order"))

    def test_a_trade_that_barely_helps_does_not_jump_the_order(self):
        self.assertEqual(next_trade(**ALL, order=["bless_pan", "wine"], prizes=SMALL, lacking={"wine": 30000}), ("bless_pan", "order"))
        self.assertEqual(next_trade(**ALL, order=["bless_pan", "wine"], prizes=SMALL, lacking={"wine": 400}), ("wine", "lacking"))

    def test_near_the_limit_it_takes_the_next_one_it_can_pay(self):
        dear = {**BIG, "gold_income": _prize(1200)}
        case = dict(reserve=1200, ceiling=2200, order=["gold_income", "gold"], prizes=dear)
        self.assertEqual(next_trade(favor=2300, **case), ("gold", "near_limit"))
        self.assertEqual(next_trade(favor=2100, **case), ("", "saving"))

    def test_the_shrine_favor_is_never_spent(self):
        self.assertEqual(next_trade(favor=2500, reserve=2450, ceiling=2200, order=["wood", "wine"], prizes=BIG), ("", "saving"))

    def test_a_full_warehouse_skips_the_good(self):
        self.assertEqual(next_trade(**ALL, order=["wine", "gold"], prizes=BIG, room={"wine": 3000}), ("gold", "order"))

    def test_nothing_to_buy(self):
        self.assertEqual(next_trade(**ALL, order=["boost_wine"], prizes=BIG), ("", "nothing_available"))


class BlockTests(unittest.TestCase):
    """The texts of the game, seen on 31/12/2026."""
    CITY = "Este item não tem qualquer efeito na cidade atual."
    WAIT = "Esta recompensa só voltará a estar disponível para ti mais tarde: 07D 00h"

    def test_why_the_button_is_off(self):
        self.assertEqual(read_block(False, self.WAIT, cost=1200, favor=100), ("recharging", 7 * 86400))
        self.assertEqual(read_block(False, "disponível para ti mais tarde: 23h 10m", cost=150, favor=900), ("recharging", 83400))
        self.assertEqual(read_block(False, self.CITY, cost=700, favor=900), ("city", 0))
        self.assertEqual(read_block(True, "", cost=700, favor=900), ("", 0))

    def test_short_of_favor_is_not_a_block_and_an_unknown_reason_is(self):
        self.assertEqual(read_block(False, "", cost=1200, favor=1100), ("", 0))
        self.assertEqual(read_block(False, "outro motivo", cost=700, favor=1100), ("unknown", 0))

    def test_the_boost_is_asked_in_a_city_of_its_good(self):
        cities = [{"id": 1, "tradegood": 1}, {"id": 2, "tradegood": 1, "produced_tradegood": 2}]
        self.assertEqual((city_for("boost_marble", cities), city_for("boost_wine", cities), city_for("boost_crystal", cities)), ("2", "1", ""))
        self.assertEqual(city_for("bless_pan", cities), "1")


class ReserveTests(unittest.TestCase):
    CITIES = [{"shrine_state": {"gods": {"1": {"progress": 0, "grace_seconds": 0}, "2": {"progress": 1000, "grace_seconds": 9},
                                         "5": {"progress": 300, "grace_seconds": 9}}}}, {"id": 2}]

    def test_grace_and_bars_of_the_gods_in_use(self):
        self.assertEqual(shrine_need(self.CITIES), (200, 900))
        self.assertEqual(shrine_need([{"id": 1}]), (0, 0))

    def test_near_the_limit_only_the_grace_is_kept(self):
        self.assertEqual(reserve_for(1500, 2200, None, self.CITIES), 900)
        self.assertEqual(reserve_for(2300, 2200, None, self.CITIES), 200)

    def test_a_number_of_the_user_wins(self):
        self.assertEqual(reserve_for(2300, 2200, 0, self.CITIES), 0)


if __name__ == "__main__":
    unittest.main()
