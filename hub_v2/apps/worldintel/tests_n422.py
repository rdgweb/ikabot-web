"""N-422: a city that left the map is not a target anymore, and leaves the queue saying so."""
from datetime import timedelta

from apps.espionage.models import SpyReport
from apps.worldintel.models import WorldDumpCity, WorldDumpIsland

from . import tests_n420
from .services.raid_queue import _drop_reason
from .services.targets import raid_targets


class GoneTests(tests_n420.TabTests):
    test_a_reading_that_ran_out_goes_to_its_own_tab = None
    def names(self):
        found = raid_targets(self.account.organization, "s78-br", min_total=0, tabs=True)
        return {t["name"] for t in found["targets"]}

    def older(self):
        """The same cities on an earlier map: that is where the island of a lost city is known from."""
        old = type(self.dump).objects.create(account=self.account, game_account=self.ga, captured_at=self.now - timedelta(days=40))
        island = WorldDumpIsland.objects.create(dump=old, island_id="32", x=50, y=50)
        WorldDumpCity.objects.create(dump=old, island=island, game_city_id="1", owner_name="Dono 1", type="city")

    def leave(self, read_at):
        self.older()
        WorldDumpCity.objects.filter(dump=self.dump, game_city_id="1").delete()
        WorldDumpIsland.objects.filter(pk=self.island.pk).update(refreshed_at=read_at)

    def test_it_leaves_after_the_island_is_read_again(self):
        self.leave(self.now + timedelta(minutes=5))
        self.assertNotIn("Aberta", self.names())
        self.assertIn("Vilhena Up", self.names())
        item = {"city": "1", "island": "32", "owner": "41", "source": "55"}
        self.assertEqual(_drop_reason(self.ga, item), "a cidade não existe mais")

    def test_a_reading_older_than_the_spying_proves_nothing(self):
        self.leave(self.now - timedelta(days=1))
        self.assertIn("Aberta", self.names())

    def test_what_is_being_raided_stays_on_screen(self):
        self.leave(self.now + timedelta(minutes=5))
        self.raid("1")
        self.assertIn("Aberta", self.names())

    def test_the_order_carries_the_spied_owner(self):
        from apps.telegram.api.webhook import _prepare_raid
        ok, prepared = _prepare_raid("1", "32", str(self.ga.pk), "55")
        self.assertTrue(ok, prepared)
        self.assertEqual(prepared[1]["target_owner_id"], "41")
        self.assertTrue(SpyReport.objects.exists())
