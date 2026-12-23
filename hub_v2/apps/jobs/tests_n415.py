"""N-415: Fundar Colônia shows the free citizens of each city, refuses a city without the 40 a colony takes, and reads them again."""
import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job
from apps.orgs.services import default_organization


def city(identifier, name, citizens):
    return {"id": identifier, "name": name, "x": 85, "y": 89, "tradegood": 2, "wood": 16426, "free_citizens": citizens,
            "buildings": [{"building": "palace", "level": 3, "position": 1}] if identifier == 1 else []}


class ColonyCitizensTests(TestCase):
    def setUp(self):
        org = default_organization()
        self.node = Node.objects.create(name="n415", organization=org)
        self.account = Account.objects.create(label="a415", organization=org, node=self.node)
        self.ga = GameAccount.objects.create(account=self.account, name="Alfa", server_id="s78-br", lobby_account_id="415", server_language="br", server_number=78, active=True)
        self.snapshot = AccountSnapshot.objects.create(account=self.account, game_account=self.ga, cities=[
            city(1, "Vazia", 1), city(2, "Cheia", 40), {**city(3, "Antiga", 0), "free_citizens": None}])
        self.client.force_login(get_user_model().objects.create_superuser("root415", "r415@example.com", "x"))
        self.url = reverse("jobs:colonize-cities")

    def create(self, source):
        return self.client.post(reverse("jobs:job-submit"), {"game_account": str(self.ga.pk), "action_code": "820", "source_city_id": str(source),
                                "coord_x": "88", "coord_y": "88", "island_id": "4493", "position": "8"}).content.decode()

    def test_a_city_without_the_citizens_is_refused_and_says_how_many_it_has(self):
        self.assertIn("Vazia tem 1 de 40 cidadãos livres", self.create(1))
        self.assertFalse(Job.objects.filter(action_code=820).exists())

    def test_a_city_with_exactly_the_citizens_and_one_never_read_are_accepted(self):
        for source in (2, 3):
            Job.objects.all().delete()
            self.create(source)
            self.assertEqual(Job.objects.filter(action_code=820, inputs_json__contains=f'"source_city_id": "{source}"').count(), 1)

    def test_only_the_city_without_citizens_is_locked(self):
        html = self.client.get(self.url, {"ga": str(self.ga.pk), "job": ""}).content.decode()
        self.assertEqual(html.count('aria-disabled="true"'), 1)
        self.assertIn("1 de 40", html)

    def test_refresh_reads_the_account_once_and_brings_the_new_numbers(self):
        first = self.client.post(self.url, {"game_account": str(self.ga.pk)}).content.decode()
        self.client.post(self.url, {"game_account": str(self.ga.pk)})
        job = Job.objects.get(game_account=self.ga, action_code=100)
        self.assertIn(f"job={job.pk}", first)
        self.snapshot.cities = [city(1, "Vazia", 55)]
        self.snapshot.save()
        Job.objects.filter(pk=job.pk).update(status="finished")
        html = self.client.get(self.url, {"ga": str(self.ga.pk), "job": str(job.pk)}).content.decode()
        self.assertNotIn("aria-disabled", html)
        self.assertNotIn("&job=", html)

    def test_refresh_stops_asking_when_the_reading_fails_or_waits(self):
        params = {"ga": str(self.ga.pk)}
        job = Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=100, status="error")
        self.assertIn("A leitura não terminou", self.client.get(self.url, {**params, "job": str(job.pk)}).content.decode())
        Job.objects.filter(pk=job.pk).update(status="queued", created_at=timezone.now() - timedelta(minutes=6))
        self.assertNotIn("&job=", self.client.get(self.url, {**params, "job": str(job.pk)}).content.decode())
        self.assertIn("A leitura não terminou", self.client.get(self.url, {**params, "job": "x"}).content.decode())

    def test_no_login_is_asked_while_the_account_rests(self):
        GameAccount.objects.filter(pk=self.ga.pk).update(login_blocked_until=timezone.now() + timedelta(hours=3))
        self.assertIn("Próximo login às", self.client.post(self.url, {"game_account": str(self.ga.pk)}).content.decode())
        self.assertFalse(Job.objects.filter(action_code=100).exists())
