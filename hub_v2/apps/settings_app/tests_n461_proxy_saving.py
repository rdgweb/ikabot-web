"""N-461: the switches of what the agents read less of, and the count of the short city reading."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot
from apps.settings_app import proxy_saving
from apps.settings_app.utils import get_setting


@override_settings(AGENT_TOKEN="t-461", AGENT_ALLOWED_IPS="")
class ProxySavingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("rodrigo", password="x")
        self.node = Node.objects.create(name="n461")
        account = Account.objects.create(label="a@b.c", email="a@b.c", node=self.node)
        self.ga = GameAccount.objects.create(account=account, name="Guepardo", server_id="s78-br", server_number=78, lobby_account_id=1)
        self.other = GameAccount.objects.create(account=account, name="Greed", server_id="s78-br", server_number=78, lobby_account_id=2)
        self.agent = {"HTTP_X_AGENT_TOKEN": "t-461", "HTTP_X_AGENT_NODE_ID": str(self.node.pk)}

    def _save(self, **data):
        self.client.force_login(self.user)
        return self.client.post(reverse("settings_app:proxy-saving"), data, HTTP_HX_REQUEST="true")

    def _settings(self):
        response = self.client.get("/api/agent/config/", {"node_id": str(self.node.pk)}, **self.agent)
        self.assertEqual(response.status_code, 200, response.content[:300])
        return response.json()["system_settings"]

    def _status(self, game_account, short_read):
        body = {"account_id": str(game_account.account_id), "game_account_id": str(game_account.pk), "cities": [],
                "base_snapshot": {"gold": 5, "short_read": short_read}, "military": {}}
        response = self.client.post("/api/agent/snapshots/", body, content_type="application/json", **self.agent)
        self.assertIn(response.status_code, (200, 201), response.content[:300])

    def test_the_agent_gets_both_on_and_no_comparison_by_default(self):
        sent = self._settings()
        self.assertEqual((sent["proxy_one_page"], sent["proxy_shared_ships"], sent["proxy_short_read_account"]), (True, True, ""))

    def test_each_part_turns_off_by_itself(self):
        page = self._save(shared_ships="1", account=str(self.ga.pk))
        self.assertContains(page, 'id="economia-proxy"')
        sent = self._settings()
        self.assertEqual((sent["proxy_one_page"], sent["proxy_shared_ships"], sent["proxy_short_read_account"]),
                         (False, True, str(self.ga.pk)))
        self._save(one_page="1", account="")
        sent = self._settings()
        self.assertEqual((sent["proxy_one_page"], sent["proxy_shared_ships"], sent["proxy_short_read_account"]), (True, False, ""))

    def test_the_comparison_is_counted_only_for_the_chosen_character(self):
        self._save(one_page="1", shared_ships="1", account=str(self.ga.pk))
        self._status(self.ga, {"checked": 9, "different": 0, "fields": {}, "cities": []})
        self._status(self.other, {"checked": 5, "different": 5, "fields": {"vinho": 5}, "cities": ["Reidan"]})
        self.assertEqual((proxy_saving.result()["checked"], proxy_saving.result()["different"]), (9, 0))
        self.assertContains(self.client.get(reverse("settings_app:list")), "9 leituras iguais")
        self._status(self.ga, {"checked": 9, "different": 1, "fields": {"cidade:endUpgradeTime": 1, "vinho": 1}, "cities": ["Duma"]})
        page = self.client.get(reverse("settings_app:list"))
        for text in ("1 de 18", "dados da cidade", "vinho", "Duma"):
            self.assertContains(page, text)

    def test_the_count_is_not_kept_with_the_account_data(self):
        self._save(one_page="1", shared_ships="1", account=str(self.ga.pk))
        self._status(self.ga, {"checked": 1, "different": 0, "fields": {}, "cities": []})
        base = AccountSnapshot.objects.get(game_account=self.ga).base_snapshot
        self.assertEqual(base["gold"], 5)
        self.assertNotIn("short_read", base)

    def test_another_character_starts_the_count_again(self):
        self._save(one_page="1", shared_ships="1", account=str(self.ga.pk))
        proxy_saving.record_comparison(self.ga.pk, {"checked": 3, "different": 1, "fields": {"bem": 1}, "cities": ["X"]})
        self._save(one_page="1", shared_ships="1", account=str(self.other.pk))
        self.assertEqual(proxy_saving.result(), {})

    def test_an_unknown_character_keeps_the_choice_and_bad_reports_are_ignored(self):
        self._save(one_page="1", shared_ships="1", account=str(self.ga.pk))
        for bad in (None, [], {"checked": "x"}, {"checked": -3}):
            proxy_saving.record_comparison(self.ga.pk, bad)
        self.assertEqual(proxy_saving.result(), {})
        self.assertEqual(get_setting(proxy_saving.SHORT_READ_ACCOUNT), str(self.ga.pk))

    def test_the_keys_are_not_listed_among_the_other_settings(self):
        self._save(one_page="1", shared_ships="1", account="")
        self.assertNotContains(self.client.get(reverse("settings_app:list")), "proxy_one_page")

    def test_it_needs_a_login(self):
        self.assertEqual(self.client.post(reverse("settings_app:proxy-saving"), {}).status_code, 302)
