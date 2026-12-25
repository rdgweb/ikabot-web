"""N-428: a player on vacation is no target: marked and kept apart in Alvos, out of the queues and of the alerts."""

from django.urls import reverse

from apps.jobs.models import Job
from apps.notifications import catalog
from apps.telegram.services.formatters import format_message
from apps.telegram.services.notifications import _resolve_destination

from .models import WorldDumpCity, WorldDumpIsland
from .services.raid_queue import _drop_reason
from .services.vacation import on_vacation, spread
from .tests_n420 import TabTests as Base


class VacationTests(Base):
    def setUp(self):
        super().setUp()
        WorldDumpCity.objects.filter(game_city_id__in=["1", "2"]).update(owner_id="41", state="vacation")
        self.org = self.account.organization

    def test_they_have_a_tab_of_their_own_and_cannot_be_chosen(self):
        names, count = self.shown(tab="vacation")
        self.assertEqual((sorted(names), count["open"], count["vacation"], count["expired"]), (["Aberta", "Vilhena Up"], 0, 2, 2))
        page = self.page(tab="vacation")
        self.assertContains(page, "De férias</span>", count=2)
        self.assertContains(page, "Espionar de novo", count=2)
        self.assertNotContains(page, 'class="tg-sel"')
        self.assertNotContains(page, "tg-individual")

    def test_a_raid_already_on_its_way_stays_under_em_saque(self):
        self.raid("1")
        self.assertEqual(self.shown(tab="raiding")[0], ["Aberta"])

    def test_an_old_page_cannot_send_it_and_says_why(self):
        self.client.post(reverse("worldintel:target-raid"), {"server_id": "s78-br", "city_id": "1", "island_id": "32", "owner_id": "41",
                                                             "back": ""}, follow=True)
        self.assertFalse(Job.objects.filter(action_code=1008).exists())
        answer = self.client.post(reverse("worldintel:target-raid"), {"server_id": "s78-br", "city_id": "1", "island_id": "32",
                                                                      "owner_id": "41", "back": ""}, follow=True)
        self.assertIn("está de férias", " ".join(str(m) for m in answer.context["messages"]))

    def test_the_queue_drops_it(self):
        self.assertEqual(_drop_reason(self.ga, {"city": "1", "island": "32", "owner": "41", "source": "55"}), "o jogador está de férias")

    def test_an_island_read_tells_it_for_every_city_of_the_player(self):
        far = WorldDumpIsland.objects.create(dump=self.dump, island_id="99", x=9, y=9)
        WorldDumpCity.objects.create(dump=self.dump, island=far, game_city_id="90", owner_id="41", type="city", state="vacation")
        WorldDumpCity.objects.create(dump=self.dump, island=far, game_city_id="91", owner_id="7", type="city", state="inactive")
        spread(self.dump, [{"cities": [{"owner_id": "41", "state": "inactive"}, {"owner_id": "7", "state": "vacation"}, {"owner_id": "0"}]}])
        self.assertEqual(on_vacation(self.org, "s78-br", ["1", "2", "90", "91"]), {"91"})
        self.assertEqual(self.shown()[1]["vacation"], 0)
        spread(self.dump, [])
        spread(self.dump, [{"cities": [{"owner_id": "41", "state": "vacation"}]}])
        self.assertEqual(on_vacation(self.org, "s78-br", ["1", "2", "90", "91"]), {"1", "2", "90", "91"})

    def test_the_notice_reaches_the_bell_and_follows_the_failure_choice_on_telegram(self):
        self.assertTrue(catalog.wants({}, "raid_ended", "bell"))
        self.assertEqual(catalog.destination("raid_ended"), "/intel/targets/")
        class Bot:
            chat_id, notify_job_failed = "9", True
        self.assertEqual(_resolve_destination(Bot, None, "raid_ended")[0], "9")
        self.assertIn("Alvo de férias: Polis", format_message("raid_ended", title="Alvo de férias: Polis", body="x"))


for name in dir(Base):                                  # only its page and helpers are wanted, not its tests again
    if name.startswith("test_"):
        setattr(VacationTests, name, None)
del Base
