"""N-449: the prize of the round, the Temple of Athena kept for its last hours, the notice and what was received."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

from apps.game.models import AccountSnapshot, AccountSnapshotHistory
from apps.game.services import miracle_rules
from apps.jobs.models import Job
from apps.piracy import hunt, prize
from apps.piracy.models import PiracyColony, PiracyPrize
from apps.piracy.tests_n441 import ENDS
from apps.piracy.tests_n441_hunt import HuntBase, reading
from apps.piracy.ranking import record
from apps.telegram.services.formatters import format_message

LAST = ENDS - timedelta(hours=5, minutes=30)
KEYS = [key for key, _name in prize.RESOURCES]


def temple(**more):
    return {"wonder_name": "Templo de Atena (Nível 5/5)", "wonder_effect": "+400% de matérias primas seguras em todos os armazéns.",
            "duration_text": "Duração: 1D", "cooldown_text": "Regeneração: 3D 12h", "activate_state": "enabled", **more}


def town(identifier, name, levels, state=None, **stock):
    return {"id": identifier, "name": name, "x": 1, "y": 1, "warehouse_capacity": 500000, **{k: 1000 for k in KEYS}, **stock,
            "buildings": [{"building": "warehouse", "level": n} for n in levels] + [{"building": "dump", "level": 9}],
            **({"miracle_state": state} if state else {})}


class PrizeBase(HuntBase):
    def setUp(self):
        super().setUp()
        self.cities([town(101, "Addio", [20], temple()), town(102, "Au revoir", [18, 18, 18, 19])])
        self.set(prize_athena=True, last_capture_points=60000)
        self.told = []
        found = patch("apps.telegram.services.notifications.notify", side_effect=lambda key, **data: self.told.append(data) or True)
        found.start()
        self.addCleanup(found.stop)

    def cities(self, cities, **base):
        AccountSnapshot._base_manager.filter(game_account=self.ga).update(cities=cities, base_snapshot={"ambrosia": 77, **base})

    def ranked(self, place=42, name="Aquiles", at=None):
        record(self.ga, reading(at or ENDS - timedelta(hours=20), (35, 70000, "Zeus", 9), (place, 53763, name, 1), (place + 5, 100, "Fim", 8)))

    def athena(self):
        return Job._base_manager.filter(action_code=11)


class ForecastTests(PrizeBase):
    def test_what_came_in_the_round_of_december(self):
        for levels, each in (([18, 18, 18, 19], 17570), ([16, 18, 18, 18, 19], 21410), ([19, 20, 20], 14210)):
            self.assertEqual(int(prize.safe_amount(town(1, "", levels)) * prize.multiplier(42)), each)
        self.assertEqual([prize.multiplier(p) for p in (0, 1, 10, 11, 20, 21, 30, 31, 50, 51)], [0, 2.75, 1, 0.875, 0.875, 0.75, 0.75, 0.5, 0.5, 0])

    def test_the_balance_by_resource_and_by_city(self):
        self.ranked()
        found = prize.forecast(self.ga, 60000, LAST)
        self.assertEqual((found["place"], found["listed"], found["reached"]), (42, 42, 39))
        self.assertEqual([(c["name"], c["each"]) for c in found["cities"]], [("Au revoir", 17570), ("Addio", 4850)])
        self.assertEqual(found["rows"][0], {"key": "wood", "name": "Madeira", "have": 2000, "prize": 22420, "lost": 0, "after": 24420})
        self.assertEqual((found["total"], found["after"], found["profit"]), (112100, 122100, 112100))
        self.assertEqual(found["with_athena"], 5 * (24050 + 87650))

    def test_what_does_not_fit_is_not_counted_and_the_colonies_are_a_cost(self):
        self.ranked()
        self.cities([town(101, "Addio", [20], wine=498000)])
        colony = PiracyColony.objects.create(game_account=self.ga, avatar_id="5", status="done", wanted_level=2)
        PiracyColony.objects.create(game_account=self.ga, avatar_id="6", status="failed")
        PiracyColony._base_manager.update(created_at=ENDS - timedelta(days=3))
        found = prize.forecast(self.ga, 60000, LAST)
        self.assertEqual((found["lost"], found["rows"][1]["after"], found["colonies"]), (2850, 500000, 1))
        self.assertEqual(found["profit"], 5 * 4850 - 2850 - 3050 - 1000, colony)

    def test_out_of_the_fifty_there_is_no_prize_unless_the_points_already_give_it(self):
        self.ranked(60)
        self.assertEqual(prize.forecast(self.ga, 60000, LAST)["place"], prize.forecast(self.ga, 60000, LAST)["reached"])
        self.assertIsNone(prize.forecast(self.ga, 50, LAST))
        self.assertIsNone(prize.forecast(self.other, 50, LAST))


class AthenaTests(PrizeBase):
    def attack(self, now):
        with patch("django.utils.timezone.now", return_value=now):
            return miracle_rules.on_attack_alert(self.ga, {"target_city_id": "101"}), miracle_rules.defense_buttons(self.ga, [])[0]["text"]

    def test_an_attack_does_not_spend_what_would_not_be_ready_at_the_end(self):
        self.ranked(at=ENDS - timedelta(days=6))
        self.assertEqual(self.attack(ENDS - timedelta(days=3)), ([], "✨ Atena (guardada p/ prêmio)"))
        self.assertFalse(self.athena().exists())
        self.assertEqual(self.attack(ENDS - timedelta(days=5))[0], ["Templo de Atena"])           # ready again in time

    def test_without_the_choice_the_defense_goes_on_as_before(self):
        self.ranked(at=ENDS - timedelta(days=6))
        self.set(prize_athena=False)
        self.assertEqual(self.attack(ENDS - timedelta(days=3))[0], ["Templo de Atena"])

    def test_in_the_last_hours_athena_goes_once_and_the_notice_after_it(self):
        self.ranked()
        prize.tick(ENDS - timedelta(hours=6, minutes=1))
        self.assertFalse(self.athena().exists())
        prize.tick(LAST)
        job = self.athena().get()
        self.assertEqual((hunt.job_inputs(job)["city"], hunt.job_inputs(job)["reason"], self.told), ("101", "prêmio da rodada de pirataria", []))
        prize.tick(LAST + timedelta(minutes=4))
        self.assertEqual(self.told, [])
        Job._base_manager.filter(pk=job.pk).update(status="finished")
        for minutes in (8, 12, 200):
            prize.tick(LAST + timedelta(minutes=minutes))
        self.assertEqual((self.athena().count(), len(self.told)), (1, 1))
        notice = self.told[0]
        self.assertEqual(notice["title"], "Prêmio da pirataria: ~112 mil em recursos")
        self.assertIn("42º lugar na lista, 39º com os pontos de agora · 60.000 pontos", notice["body"])
        self.assertIn("Prêmio: +22.420 de cada recurso, 112.100 no total", notice["body"])
        self.assertIn("Madeira       2.000      24.420", notice["table"])
        self.assertIn("Atena ativada em Addio; se ela contar, o prêmio vai a 558 mil", notice["after"])
        self.assertIn("Ambrosia: tem 77 · ganhou 0", notice["after"])
        self.assertLessEqual(max(map(len, notice["table"].splitlines())), 32)                    # a phone shows it whole

    def test_the_notice_does_not_wait_for_ever_and_tells_what_happened(self):
        self.ranked()
        prize.tick(LAST)
        prize.tick(LAST + timedelta(minutes=31))
        self.assertIn("Atena pedida", self.told[0]["after"])

    def test_no_temple_or_a_busy_one_still_gives_the_notice(self):
        self.ranked()
        self.cities([town(101, "Addio", [20])])
        prize.tick(LAST)
        self.assertIn("Sem Templo de Atena", self.told[0]["after"])
        PiracyPrize.objects.all().delete()
        self.cities([town(101, "Addio", [20], temple(activate_state="hidden", cooldown_text="Tempo restante de regeneração: 15h"))])
        prize.tick(LAST)
        self.assertIn("Atena ainda regenerando", self.told[1]["after"])
        self.assertFalse(self.athena().exists())

    def test_out_of_the_ranking_or_turned_off_nothing_happens(self):
        prize.tick(LAST)
        self.ranked(60)
        self.set(last_capture_points=10)
        prize.tick(LAST)
        self.set(prize_athena=False, last_capture_points=90000)
        prize.tick(LAST)
        self.assertEqual((self.told, self.athena().count()), ([], 0))

    def test_the_ambrosia_that_came_in_is_summed_and_what_was_spent_does_not_count(self):
        self.ranked(at=ENDS - timedelta(days=6))
        for days, amount in ((5, 70), (4, 75), (3, 60), (2, 62)):
            self.cities([town(101, "Addio", [20])], ambrosia=amount)
            prize.tick(ENDS - timedelta(days=days))
        self.assertEqual(PiracyPrize.objects.get().ambrosia_gained, 7)


class ResultTests(PrizeBase):
    def paid(self, minutes, *cities):
        AccountSnapshotHistory.objects.create(account=self.account, game_account=self.ga, captured_at=ENDS + timedelta(minutes=minutes), cities=list(cities))

    def result(self, times=1):
        self.ranked()
        prize.tick(LAST)
        self.athena().update(status="finished")
        prize.tick(LAST + timedelta(minutes=5))
        rise = {k: 1000 + 17570 * times for k in KEYS}
        self.paid(-10, town(101, "Addio", [20]), town(102, "Au revoir", [73]))
        self.paid(10, town(101, "Addio", [20], wood=1400), town(102, "Au revoir", [73]))
        self.paid(25, town(101, "Addio", [20], wood=1400), town(102, "Au revoir", [73], **{**rise, "wood": 9000 + 17570 * times, "crystal": 900 + 17570 * times}))
        prize.tick(ENDS + timedelta(minutes=30))
        self.assertEqual(len(self.told), 1)                                 # one city was not read yet
        self.paid(35, town(101, "Addio", [20], **{**{k: 1000 + 4850 * times for k in KEYS}, "wood": 1400 + 4850 * times}), town(102, "Au revoir", [73]))
        prize.tick(ENDS + timedelta(minutes=40))
        prize.tick(ENDS + timedelta(minutes=45))
        return self.told[1:]

    def test_the_prize_that_came_as_expected(self):
        told = self.result()
        self.assertEqual([t["title"] for t in told], ["Prêmio recebido: 112.100 em recursos"])
        self.assertEqual(told[0]["body"], "Esperado: 112.100\nAtena não aumentou o prêmio")
        self.assertEqual(PiracyPrize.objects.get().received["102"], {"each": 17570, "exact": True})

    def test_the_prize_that_athena_raised(self):
        self.assertIn("Atena aumentou o prêmio", self.result(5)[0]["body"])

    def test_no_reading_after_the_end_closes_in_silence(self):
        self.ranked()
        prize.tick(LAST)
        prize.tick(LAST + timedelta(minutes=31))
        prize.tick(ENDS + timedelta(hours=5))
        self.assertIsNone(PiracyPrize.objects.get().closed_at)
        prize.tick(ENDS + timedelta(hours=13))
        self.assertIsNotNone(PiracyPrize.objects.get().closed_at)
        self.assertEqual(len(self.told), 1)


class PageTests(PrizeBase):
    def test_the_table_is_aligned_and_safe_in_the_message(self):
        text = format_message("piracy_cycle", title="Prêmio", body="42º lugar", ga_name="Aquiles", table="Casa <b>  10", after="Cabe tudo & mais")
        self.assertTrue(text.endswith("42º lugar\n\n<pre>Casa &lt;b&gt;  10</pre>\nCabe tudo &amp; mais"), text)

    def test_the_job_page_shows_it(self):
        now = timezone.now()
        entries = [{"place": p, "score": points, "player_name": n, "avatar_id": str(i), "target_city_id": "", "target_island_id": "1"}
                   for p, points, n, i in ((35, 70000, "Zeus", 9), (42, 53763, "Aquiles", 1))]
        record(self.ga, {"updated_at": int(now.timestamp()), "time_left": int(timedelta(days=2, hours=20).total_seconds()), "entries": entries})
        page = self.client.get(f"/jobs/{self.job.pk}/").content.decode()
        for text in ("Prêmio esperado em", "112.100", "Au revoir", "17.570", "guardada", "Cabe tudo"):
            self.assertIn(text, page)

    def test_the_settings_keep_their_limits(self):
        self.assertEqual({k: hunt.options({"prize_athena": "true", "prize_hours": 99})[k] for k in ("prize_athena", "prize_hours")}, {"prize_athena": True, "prize_hours": 20})
        self.assertFalse(hunt.options({})["prize_athena"])

    def test_the_service_cycle_looks_at_it_every_few_minutes(self):
        cache.delete("piracy:prize")
        with patch.object(prize.PiracyPrize._base_manager, "filter", wraps=prize.PiracyPrize._base_manager.filter) as looked:
            prize.tick()
            prize.tick()
        self.assertEqual(looked.call_count, 1)
