"""N-471: the world map is read from a town with a pirate fortress, and the form says when the character has none."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot
from apps.jobs.services.world_dump import fortress_town, readers
from apps.orgs.models import Organization


def town(pk, name, level=0):
    return {"id": pk, "name": name, "x": 10, "y": 20, "buildings": [{"building": "townHall", "level": 30}]
            + ([{"building": "pirateFortress", "level": level}] if level else [])}


class WorldDumpReaderTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("rdg", "rdg@example.com", "x")
        self.node = Node.objects.create(name="agente", transport="https")
        self.account = Account.objects.create(node=self.node, label="Conta", email="c@example.com", password_enc="x")
        self.blind, self.seer = self.character("Aquiles", 1), self.character("Heitor", 2)
        self.cities(self.blind, town(1, "Kasi"))
        self.cities(self.seer, town(2, "Atena", 3), town(3, "Addio", 20))

    def character(self, name, number, server="s78-br", account=None):
        return GameAccount._base_manager.create(account=account or self.account, lobby_account_id=number, server_id=server, server_language="br",
                                                server_number=78, name=name, active=True)

    def cities(self, ga, *towns):
        AccountSnapshot._base_manager.update_or_create(game_account=ga, defaults={"account": ga.account, "cities": list(towns)})

    def test_the_highest_fortress_reads_the_map(self):
        self.assertEqual(fortress_town([town(2, "Atena", 3), town(3, "Addio", 20)]), {"name": "Addio", "level": 20})
        self.assertIsNone(fortress_town([town(1, "Kasi")]))
        self.assertIsNone(fortress_town(None))

    def test_who_has_no_fortress_is_told_and_only_mates_of_the_world_are_offered(self):
        other = Organization.objects.create(name="Outra", slug="outra")
        away = Account._base_manager.create(node=self.node, label="Outra", email="o@example.com", password_enc="x", organization=other)
        self.cities(self.character("Alheio", 3, account=away), town(8, "Longe", 25))
        self.cities(self.character("Ulisses", 4, server="s12-br"), town(9, "Itaca", 25))
        told = readers(self.blind)
        self.assertTrue(told["blind"])
        self.assertEqual([c["ga"].name for c in told["others"]], ["Heitor"])
        self.assertFalse(readers(self.seer)["blind"])
        self.assertEqual([c["ga"].name for c in readers(self.blind, [str(self.seer.pk)])["chosen"]], ["Aquiles", "Heitor"])

    def test_a_character_never_read_is_not_called_blind(self):
        told = readers(self.character("Novo", 5))
        self.assertEqual((told["blind"], told["chosen"][0]["known"]), (False, False))

    def test_the_form_shows_it(self):
        self.client.force_login(self.user)
        for ga, text in ((self.blind, "Aquiles não tem fortaleza"), (self.seer, "lê de Addio · fortaleza nível 20")):
            with self.subTest(ga=ga.name):
                self.assertContains(self.client.get(reverse("jobs:job-form"), {"ga": str(ga.pk), "action": 602}), text)
