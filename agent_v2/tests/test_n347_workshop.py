"""N-347: the Workshop is read whole (cargo of the merchant ship / freighter included), once a week at least; the
ships carry what their cargo level says; 1203 only researches the branches marked and holds its crystal."""
import importlib.util
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from game_client.actions.workshop import WorkshopAction
from runners.check_status import CheckStatusRunner
from runners.military import UpgradeUnitsRunner, levels_from_units, workshop_label

# other test modules leave a stand-in of services.resource_transport behind; load the real file
_SPEC = importlib.util.spec_from_file_location(
    "n347_resource_transport", Path(__file__).resolve().parents[1] / "services" / "resource_transport.py")
_TRANSPORT = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _TRANSPORT   # dataclasses look the module up
_SPEC.loader.exec_module(_TRANSPORT)
account_ship_capacity, split_shipment = _TRANSPORT.account_ship_capacity, _TRANSPORT.split_shipment

SWORD = "//gf1.geo.gfsrv.net/cdn56/sword.png"


def _branch(name, desc, level, effect, nxt=None, error=""):
    out = {"upgradeTypeName": name, "upgradeTypeDesc": desc, "errorText": error,
           "currentLevel": {"upgradeName": "x", "upgradeLevel": level, "upgradeEffect": effect, "upgradeImage": SWORD}}
    if nxt:
        out["nextLevel"] = {"upgradeName": "y", "upgradeLevel": level + 1, "upgradeEffect": nxt[0], "goldCosts": nxt[1],
                            "crystalCosts": nxt[2], "duration": "1h", "upgradeImage": SWORD}
    return out


DATA = {
    "completeData": {
        "301": {"offensive": _branch("Ataque", "Dano", 5, 25, (30, 1000, 400)),
                "defensive": _branch("Defesa", "Armadura", 3, 15, (20, 900, 300))},
        "204": {"capacity": _branch("Redes de Carga", "Carga", 2, 1000, (1500, 5000, 2000), error="Nível do edifício insuficiente!")},
    },
    "unitDetails": {"301": {"unitName": "Fundeiro"}, "204": {"unitName": "Cargueiro"}},
}


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.state = WorkshopAction.__new__(WorkshopAction)._parse_template_data(DATA, gold=0)

    def test_every_branch_is_kept_with_level_and_picture_even_blocked(self):
        units = self.state["units"]
        self.assertEqual(levels_from_units(units), {"301": {"offensive": 5, "defensive": 3}, "204": {"capacity": 2}})
        cargo = units["204"]["branches"][0]
        self.assertEqual((cargo["key"], cargo["image"], cargo["next"]["blocked"]), ("capacity", SWORD, "Nível do edifício insuficiente!"))

    def test_only_what_can_start_is_offered_to_research(self):
        self.assertEqual({(i["unit_id"], i["branch"]) for i in self.state["improvements"]}, {(301, "offensive"), (301, "defensive")})
        attack = next(i for i in self.state["improvements"] if i["branch"] == "offensive")
        self.assertEqual(workshop_label(attack), "Fundeiro - Dano 6")


class PickTests(unittest.TestCase):
    def test_a_branch_left_unmarked_is_not_researched(self):
        runner = UpgradeUnitsRunner.__new__(UpgradeUnitsRunner)
        runner.log = MagicMock()
        state = WorkshopAction.__new__(WorkshopAction)._parse_template_data(DATA, gold=0)
        for imp in state["improvements"]:
            imp["id"] = imp["unit_id"] * 10 + (1 if imp["branch"] == "offensive" else 2)
        pick = lambda limits: runner._pick_improvement(state["improvements"], {"fundeiro": limits}, False,
                                                       "Atena", "j", "offensive_first")
        self.assertEqual(pick({"offensive": -1, "defensive": 0})["branch"], "defensive")
        self.assertEqual(pick({"offensive": 0, "defensive": -1})["branch"], "offensive")
        self.assertIsNone(pick({"offensive": 5, "defensive": -1}))          # already at 5
        self.assertEqual(pick({"offensive": None, "defensive": None})["branch"], "offensive")   # older jobs: no limit


class CargoTests(unittest.TestCase):
    def test_the_ships_carry_what_their_cargo_level_says(self):
        self.assertEqual(account_ship_capacity({}), (500, 50_000))
        self.assertEqual(account_ship_capacity({"unit_improvements": {"201": {"capacity": 3}, "204": {"capacity": 4}}}),
                         (560, 52_000))

    def test_freighters_are_filled_to_their_real_cargo(self):
        splits = split_shipment({"wood": 104_000}, threshold=30_000, free_freighters=5, freighter_capacity=52_000)
        self.assertEqual(splits, [({"wood": 104_000}, True)])
        # with the base cargo the same load would leave 4,000 for merchant ships
        splits = split_shipment({"wood": 104_000}, threshold=30_000, free_freighters=5)
        self.assertEqual([(chunk["wood"], freighter) for chunk, freighter in splits], [(100_000, True), (4_000, False)])


class WeeklyReadingTests(unittest.TestCase):
    def test_the_workshop_is_read_when_the_last_reading_is_over_a_week_old(self):
        cities = [{"id": 1, "buildings": [{"building": "workshop", "position": 9}]}]
        fresh = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        self.assertTrue(CheckStatusRunner.workshop_refresh_needed(cities, {}))
        self.assertTrue(CheckStatusRunner.workshop_refresh_needed(cities, {"workshop": {"read_at": old}}))
        self.assertFalse(CheckStatusRunner.workshop_refresh_needed(cities, {"workshop": {"read_at": fresh}}))
        self.assertFalse(CheckStatusRunner.workshop_refresh_needed([{"id": 2, "buildings": []}], {}))


if __name__ == "__main__":
    unittest.main()
