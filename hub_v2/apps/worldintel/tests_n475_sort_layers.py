"""N-475: the colony the piracy leaves behind is no city to raid from, and the targets sort in layers."""
from datetime import timedelta

from django.utils import timezone

from apps.game.models import AccountSnapshot
from apps.piracy.models import PiracyColony

from .services.targets import _own_cities, raid_targets, sort_layers, sort_targets
from .tests_n420 import TabTests as Base


def target(name, hours, marble, total=None, **more):
    now = timezone.now()
    return {"name": name, "total": total or marble, "trip": int(hours * 3600), "troops": 0, "ships": 0, "garrison_at": now, "owner": name,
            "ally": "", "read_at": now, "expires_at": now + timedelta(days=1), "multi": False,
            "resources": [{"key": "marble", "amount": marble}], **more}


class ColonyTests(Base):
    def colony(self, status, town="777"):
        cities = AccountSnapshot.objects.get(game_account=self.ga).cities
        if not any(c["id"] == int(town) for c in cities):
            AccountSnapshot.objects.filter(game_account=self.ga).update(cities=[*cities, {"id": int(town), "x": 50, "y": 51, "name": "Polis"}])
        PiracyColony.objects.update_or_create(game_account=self.ga, town_id=town, defaults={"status": status})

    def places(self):
        return {c[5] for c in _own_cities(self.account.organization, "s78-br")}

    def test_it_is_never_a_way_out_while_it_is_the_piracys(self):
        before = self.places()
        for status in (PiracyColony.BUILDING, PiracyColony.READY, PiracyColony.LEAVING, PiracyColony.DONE):
            self.colony(status)
            self.assertEqual(self.places(), before)
            for t in raid_targets(self.account.organization, "s78-br", min_total=0)["targets"]:
                self.assertNotIn("777", [c["city_id"] for a in t["accounts"] for c in a["cities"]])

    def test_one_that_could_not_be_abandoned_is_a_city_again(self):
        before = self.places()
        self.colony(PiracyColony.FAILED)
        self.assertEqual(self.places(), before | {"777"})


class LayerTests(Base):
    def names(self, rows, by, direction=""):
        return "".join(t["name"] for t in sort_targets(rows, sort_layers(by, direction)))

    def test_near_and_then_marble_compares_the_trip_by_the_hour(self):
        rows = [target("a", 1.2, 50_000), target("b", 1.9, 900_000), target("c", 0.8, 10_000), target("d", 2.1, 5_000_000)]
        self.assertEqual(self.names(rows, "near"), "cabd")
        self.assertEqual(self.names(rows, "near,marble"), "cbad")
        self.assertEqual(self.names(rows, "near,marble", ",rev"), "cabd")
        self.assertEqual(self.names(rows, "near,marble", "rev,"), "dbac")

    def test_marble_and_then_near_compares_the_stock_in_steps(self):
        rows = [target("a", 5, 1_900_000), target("b", 1, 1_100_000), target("c", 1, 300_000)]
        self.assertEqual(self.names(rows, "marble"), "abc")
        self.assertEqual(self.names(rows, "marble,near"), "bac")

    def test_the_unknown_and_the_multi_stay_last_in_every_layer(self):
        rows = [target("a", 0, 900_000), target("b", 3, 10_000), target("m", 1, 900_000, multi=True)]
        self.assertEqual(self.names(rows, "near,marble"), "bam")
        self.assertEqual(self.names(rows, "near,marble", "rev,rev"), "bam")

    def test_what_the_address_says_is_cleaned(self):
        self.assertEqual(sort_layers(), [("", False)])
        self.assertEqual(sort_layers("x", "rev"), [("", False)])
        self.assertEqual(sort_layers("near,near,marble,wine,wood", ",,rev"), [("near", False), ("marble", True), ("wine", False)])
        self.assertEqual(sort_layers("near,", ",rev"), [("near", False), ("", True)])

    def test_the_page_shows_the_layers_and_stops_at_three(self):
        page = self.page("", res="near,marble", dir=",rev")
        self.assertEqual(page.context["layers"], [{"key": "near", "reverse": False}, {"key": "marble", "reverse": True}])
        self.assertContains(page, '<input type="hidden" name="res" value="near,marble">', html=True)
        self.assertContains(page, '<input type="hidden" name="dir" value=",rev">', html=True)
        self.assertContains(page, 'class="tg-add"')
        self.assertContains(page, "data-tg-drop title", count=2)
        self.assertNotContains(self.page(res="near,marble,wine"), 'class="tg-add"')
        self.assertNotContains(self.page(), "data-tg-drop title")
