"""N-440: a change on an island opens the map on it, with the trip from one's own nearest city; every island that
changed is listed, not only the last one."""
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.apps import apps as registry
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.espionage.services.travel import journey_seconds
from apps.game.models import AccountSnapshot
from apps.notifications import services
from apps.notifications.models import Notification, NotificationPreference
from apps.orgs.models import Membership, Organization
from apps.telegram.models import MessageAudit
from apps.telegram.services.notifications import _island_map_button

from .models import IslandChange, WorldDump, WorldDumpIsland
from .services import changes


class IslandChangeTests(TestCase):
    def setUp(self):
        cache.clear()
        self.node = Node.objects.create(name="Agente", transport="https")
        self.account = Account.objects.create(node=self.node, label="A", email="a@example.com", password_enc="x")
        self.org = self.account.organization
        self.watcher = self.character("Vigia", [{"id": 1, "x": 40, "y": 50, "name": "Longe"}])
        self.near = self.character("Outro", [{"id": 2, "x": 49, "y": 50, "name": "Perto",
                                              "buildings": [{"building": "marineChartArchive", "level": 20}]}])
        self.dump = WorldDump.objects.create(account=self.account, game_account=self.watcher, captured_at=timezone.now())
        for k, (x, y) in enumerate(((50, 50), (52, 50), (49, 50), (60, 60))):
            WorldDumpIsland.objects.create(dump=self.dump, island_id=str(k + 1), x=x, y=y, name=f"Ilha {k}")
        self.user = get_user_model().objects.create_superuser(username="admin", password="pw")
        Membership.objects.get_or_create(user=self.user, organization=self.org)
        NotificationPreference.objects.create(user=self.user, data={"island_monitor": {"bell": True}})
        self.client.force_login(self.user)

    def character(self, name, cities, account=None):
        account = account or self.account
        ga = GameAccount.objects.create(account=account, lobby_account_id=GameAccount.objects.count() + 1, name=name,
                                        server_id="s78-br", server_number=78, server_language="br")
        AccountSnapshot.objects.create(account=account, game_account=ga, cities=cities)
        return ga

    def told(self, coords, text, ga=None):
        changes.record(ga or self.watcher, coords, text)
        services.from_game_event("island_monitor", game_account=ga or self.watcher, title=f"Mudança na ilha {coords}",
                                 body=f"🏝 Ilha {coords}\n{text}", changes=text)

    def open(self, notice):
        return self.client.get(reverse("notifications:open", args=[notice.pk]))["Location"]

    def test_four_islands_in_one_notice_are_all_named_and_all_on_the_map(self):
        for coords in ("[50:50]", "[52:50]", "[49:50]", "[60:60]"):
            self.told(coords, f"➖ Cidade de {coords} sumiu (era de Fulano)")
        notice = Notification.objects.get(kind="island_monitor")
        self.assertEqual((notice.title, notice.count), ("Mudança em 4 ilhas", 4))
        for coords in ("50:50", "52:50", "49:50", "60:60"):
            self.assertIn(f"[{coords}]", notice.body)
        page = self.client.get(self.open(notice))
        self.assertContains(page, 'data-at="60:60"')
        self.assertContains(page, "data-since=")
        rows = self.client.get(reverse("worldintel:atlas") + page.context["map_query"] + "&changes=24").json()["changes"]
        self.assertEqual({(r["x"], r["y"]) for r in rows}, {(50, 50), (52, 50), (49, 50), (60, 60)})
        self.assertIn("sumiu", rows[0]["lines"][0])

    def test_one_island_says_what_changed(self):
        self.told("[50:50]", "➕ Fulano [ABC] colonizou Polis")
        notice = Notification.objects.get(kind="island_monitor")
        self.assertEqual(notice.title, "Mudança na ilha [50:50]")
        self.assertIn("Fulano [ABC] colonizou Polis", notice.body)

    def test_a_group_keeps_the_time_of_its_first_change(self):
        self.told("[50:50]", "a")
        first = Notification.objects.get(kind="island_monitor")
        Notification.objects.filter(pk=first.pk).update(url=changes.map_url("50:50", "s78-br", timezone.now() - timedelta(hours=30)))
        self.told("[52:50]", "b")
        since = int(Notification.objects.get(kind="island_monitor").url.split("since=")[1])
        self.assertAlmostEqual(timezone.now().timestamp() - since, 30 * 3600, delta=60)

    def test_the_trip_leaves_from_my_nearest_city_with_its_archive(self):
        changes.record(self.watcher, "[52:50]", "x")
        changes.record(self.near, "[49:50]", "y")
        trip = {(r["x"], r["y"]): r["near"] for r in changes.recent(self.org, "s78-br")}
        self.assertEqual((trip[52, 50]["city"], trip[52, 50]["player"], trip[52, 50]["archive"]), ("Perto", "Outro", 20))
        self.assertEqual(trip[52, 50]["seconds"], journey_seconds(3, 60, 20))
        self.assertEqual((trip[49, 50]["distance"], trip[49, 50]["time"]), (0, "10min"))
        self.account.game_accounts.filter(pk=self.near.pk).update(active=False)      # a stopped character does not travel
        self.assertEqual({r["near"]["city"] for r in changes.recent(self.org, "s78-br")}, {"Longe"})

    def test_the_same_change_told_twice_shows_once_and_the_period_counts(self):
        changes.record(self.watcher, "[50:50]", "➖ A sumiu\n➕ B")
        changes.record(self.near, "[50:50]", "➖ A sumiu")
        IslandChange.objects.create(game_account=self.watcher, server_id="s78-br", x=52, y=50, text="antiga",
                                    seen_at=timezone.now() - timedelta(days=3))
        day = changes.recent(self.org, "s78-br")
        self.assertEqual([sorted(r["lines"]) for r in day], [sorted(["➖ A sumiu", "➕ B"])])
        self.assertEqual(len(changes.recent(self.org, "s78-br", 168)), 2)

    def test_another_organization_never_sees_them(self):
        other = Organization.objects.create(name="Outra", slug="outra")
        account = Account._base_manager.create(node=self.node, label="B", email="b@example.com", password_enc="x", organization=other)
        ga = self.character("Alheio", [{"id": 9, "x": 50, "y": 51, "name": "Alheia"}], account)
        changes.record(ga, "[50:50]", "segredo")
        self.assertEqual(changes.recent(self.org, "s78-br"), [])
        self.assertEqual(changes.recent(other, "s78-br")[0]["near"]["city"], "Alheia")

    def test_a_world_without_a_map_still_lists_them(self):
        WorldDump.objects.all().delete()
        changes.record(self.watcher, "[50:50]", "➖ A <b>sumiu</b>")
        page = self.client.get("/intel/map/?changes=50:50&world=s78-br")
        self.assertContains(page, "[50:50]")
        self.assertContains(page, "&lt;b&gt;sumiu")

    def test_a_notice_from_before_opens_the_map_too(self):
        changes.record(self.watcher, "[50:50]", "x")
        old = Notification.objects.create(user=self.user, organization=self.org, category="jogo", kind="island_monitor",
                                          title="Mudança na ilha [50:50]", url="/intel/islands/?q=50:50")
        self.assertTrue(self.open(old).startswith("/intel/map/?changes=50:50&world=s78-br&since="))
        unknown = Notification.objects.create(user=self.user, organization=self.org, category="jogo", kind="island_monitor",
                                              title="Mudança na ilha [1:1]", url="/intel/islands/?q=1:1")
        self.assertEqual(self.open(unknown), "/intel/islands/?q=1:1")

    def test_the_telegram_button_needs_a_public_address(self):
        with override_settings(SITE_URL="https://hub.example"):
            button = _island_map_button(self.watcher, "[50:50]")["inline_keyboard"][0][0]
        self.assertEqual(button["url"], "https://hub.example/intel/map/?changes=50:50&world=s78-br")
        with override_settings(SITE_URL="http://localhost:8000"):
            self.assertIsNone(_island_map_button(self.watcher, "[50:50]"))

    def test_the_agent_notice_is_kept(self):
        from apps.telegram.api import notify as api

        with patch.object(api, "notify", return_value=True) as sent, override_settings(AGENT_TOKEN="t", AGENT_ALLOWED_IPS=""):
            response = self.client.post(
                "/api/agent/notify/", content_type="application/json", HTTP_X_AGENT_TOKEN="t", HTTP_X_AGENT_NODE_ID=str(self.node.pk),
                data={"event": "island_monitor", "game_account_id": str(self.watcher.pk), "title": "Mudança na ilha [50:50]",
                      "body": "🏝 Ilha [50:50]\n➖ A sumiu",
                      "metadata": {"coords": "[50:50]", "changes": [{"kind": "removed", "city": "Polis", "owner": "Fulano"}]}})
        self.assertEqual((response.status_code, sent.called), (200, True))
        self.assertEqual(IslandChange.objects.get().text, "➖ Polis sumiu (era de Fulano)")

    def test_the_last_week_of_the_history_comes_in(self):
        for days, body in ((1, "nova"), (9, "velha")):
            audit = MessageAudit.objects.create(channel="island_monitor", game_account=self.watcher, title="Mudança na ilha [50:50]",
                                                body=f"🏝 Ilha\n➖ {body}", context_json="{}")
            MessageAudit.objects.filter(pk=audit.pk).update(created_at=timezone.now() - timedelta(days=days))
        import_module("apps.worldintel.migrations.0011_island_change").keep_last_week(registry, None)
        self.assertEqual([c.text for c in IslandChange.objects.all()], ["➖ nova"])
