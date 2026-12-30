"""N-391: Proxies and Partilha de IP say who is behind each lobby, by world, with the same numbers."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Account, GameAccount, Node
from apps.diplomacy import exit_ips, sharing
from apps.diplomacy.models import ExitIPCrossing, ExitIPRecord, IPSharingSnapshot
from apps.proxy import people
from apps.proxy.board import board_context
from apps.proxy.models import AccountProxyReservation, ProxyProfile


class LobbyScopeTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("n391", "n391@example.com", "x-n391-pass")
        self.client.force_login(self.user)
        node = Node.objects.create(name="no-391")
        self.lobby = Account.objects.create(label="Lobby A", node=node)
        self.idle = Account.objects.create(label="Lobby B", node=node)
        n = 0
        for lobby, world, active, blocked, count in ((self.lobby, "s78-br", True, False, 3), (self.lobby, "s590-en", True, True, 2),
                                                     (self.idle, "s61-br", False, False, 1)):
            for _ in range(count):
                n += 1
                GameAccount.objects.create(account=lobby, lobby_account_id=n, name=f"P{n}", server_id=world,
                                           server_number=int(world[1:3]), server_language=world[-2:], active=active, blocked=blocked)
        now = timezone.now()
        self.proxies = []
        for k, (lobby, traffic) in enumerate(((self.lobby, now), (self.lobby, None), (self.idle, now))):
            proxy = ProxyProfile.objects.create(address=f"198.51.100.{k + 1}", port=8000, active=True,
                                                last_test_status=True, last_test_at=now)
            AccountProxyReservation.objects.create(account=lobby, proxy_profile=proxy)
            self.proxies.append(proxy)

    def test_characters_by_world_match_the_ones_partilha_considers(self):
        data = people.characters()[self.lobby.pk]
        self.assertEqual([(w["server"], w["on"], w["blocked"], w["off"]) for w in data["worlds"]], [("s78-br", 3, 0, 0), ("s590-en", 0, 2, 0)])
        self.assertEqual(data["on"], sharing.accounts().filter(account=self.lobby).count())
        self.assertEqual(people.characters()[self.idle.pk]["on"], 0)

    def test_agreements_count_only_pairs_of_the_same_lobby_and_world(self):
        found = people.agreements()
        self.assertEqual(found[self.lobby.pk]["total"], 3)          # 3 characters in the same world
        self.assertEqual(found[self.lobby.pk]["active"], 0)
        self.assertNotIn(self.idle.pk, found)

    def test_board_filters_by_world_and_by_active_characters(self):
        names = lambda **kw: {c["account"].label for c in board_context(**kw)["lobby_cards"]}
        self.assertEqual(names(), {"Lobby A", "Lobby B"})
        self.assertEqual(names(world="s78-br"), {"Lobby A"})
        self.assertEqual(names(people="off"), {"Lobby B"})
        self.assertEqual(names(world="s590-en", people="on"), set())
        everything = board_context(people="on")
        self.assertEqual({r["holder_id"] for r in everything["rows"]}, {self.lobby.pk})

    def test_use_and_reserve_are_counted_apart(self):
        stock = board_context()["stock"]
        self.assertEqual((stock["used"], stock["reserve"]), (0, 3))         # nobody has left yet
        tabs = {key: count for key, _label, count in board_context()["tabs"]}
        self.assertEqual((tabs["used"], tabs["reserve"]), (stock["used"], stock["reserve"]))

    def seen(self, ga, proxy, first, last, ip=""):
        now = timezone.now()
        ExitIPRecord.objects.create(game_account=ga, account=ga.account, ip=ip or proxy.address, proxy_label=f"P{proxy.pk}",
                                    first_seen=now - first, last_seen=now - last)

    def test_in_use_is_where_the_lobby_really_left_on_both_pages(self):
        hour, day = timedelta(hours=1), timedelta(days=1)
        ga = GameAccount.objects.filter(account=self.lobby, server_id="s78-br").first()
        agent = ProxyProfile.objects.create(address="198.51.100.9", port=8000, active=True, last_test_status=True,
                                            assigned_node=self.lobby.node)
        self.seen(ga, self.proxies[0], 2 * day, timedelta(minutes=3))       # the usual one, still in use
        self.seen(ga, agent, 5 * hour, 5 * hour)                            # its proxy failed once: out by the agent's
        board = board_context()
        card = {c["account"].label: c for c in board["lobby_cards"]}
        self.assertEqual(card["Lobby A"]["exit"]["label"], f"P{self.proxies[0].pk}")
        self.assertEqual([d["label"] for d in card["Lobby A"]["detours"]], [f"P{agent.pk}"])
        self.assertIsNone(card["Lobby B"]["exit"])                          # reserved, but nobody left through it
        kinds = {r["proxy"].pk: r["kind"] for r in board["rows"]}
        self.assertEqual([kinds[p.pk] for p in (*self.proxies, agent)], ["used", "reserve", "reserve", "reserve"])
        history = exit_ips.history_context()
        self.assertEqual((history["ips_now"], history["lobbies_now"]), (board["stock"]["used"], board["stock"]["lobbies"]))
        lobby = next(i for i in history["lobby_exits"] if i["account"].pk == self.lobby.pk)
        self.assertEqual((lobby["now"]["label"], [d["label"] for d in lobby["detours"]]),
                         (f"P{self.proxies[0].pk}", [f"P{agent.pk}"]))
        self.assertEqual([(c["kind"], c["text"]) for c in history["changes"]],
                         [("detour", f"P{self.proxies[0].pk} → P{agent.pk} → P{self.proxies[0].pk}")])
        self.assertEqual((history["changes_count"], history["detours_count"]), (0, 1))
        for url in (reverse("proxy:list"), reverse("diplomacy:ip-history")):
            html = self.client.get(url).content.decode()
            self.assertIn("exl dt", html)
            self.assertNotIn("198.51.100.1<", html)                         # the address stays masked

    def test_an_old_crossing_is_history_and_not_an_alarm(self):
        day = timedelta(days=1)
        a = GameAccount.objects.filter(account=self.lobby, server_id="s78-br").first()
        b = GameAccount.objects.create(account=self.idle, lobby_account_id=99, name="Outro", server_id="s78-br",
                                       server_number=78, server_language="br")
        crossing = ExitIPCrossing.objects.create(ip="198.51.100.40", game_account_a=a, game_account_b=b,
                                                 first_at=timezone.now() - 40 * day, last_at=timezone.now() - 28 * day)
        context = exit_ips.history_context(period="90")
        self.assertEqual((context["alert_count"], context["past_count"], exit_ips.open_alerts()), (0, 1, 0))
        crossing.last_at = timezone.now()
        crossing.save()
        context = exit_ips.history_context(period="90")
        self.assertEqual((context["alert_count"], context["past_count"], exit_ips.open_alerts()), (1, 0, 1))

    def test_both_pages_show_the_scope(self):
        html = self.client.get(reverse("proxy:list") + "?world=s78-br&people=on").content.decode()
        self.assertIn("px-scope", html)
        self.assertIn("3 ativos", html)
        self.assertIn("2 bloqueados", html)
        self.assertIn("&world=s78-br&people=on", html.replace("&amp;", "&"))       # the tabs keep the filter
        for ga in GameAccount.objects.filter(account=self.lobby, server_id="s78-br"):
            ExitIPRecord.objects.create(game_account=ga, account=self.lobby, ip="198.51.100.1", proxy_label="x",
                                        first_seen=timezone.now() - timedelta(days=9), last_seen=timezone.now() - timedelta(days=2))
            IPSharingSnapshot.objects.create(game_account=ga, peers=[{"name": "P1", "player_id": "1", "state": "active"}], checked_at=timezone.now(), exit_ip="198.51.100.1",
                                             source_node_id=self.lobby.node_id)
        html = self.client.get(reverse("diplomacy:ip-sharing")).content.decode()
        self.assertIn("Mesmo IP visto " + timezone.localtime(timezone.now() - timedelta(days=2)).strftime("%d/%m"), html)
        self.assertIn("<b>3</b> personagens ativos", html)
        self.assertIn('data-world="s78-br"', html)

    def test_a_scope_value_from_the_address_bar_is_escaped(self):
        html = self.client.get(reverse("proxy:list") + '?world="><script>x</script>').content.decode()
        self.assertNotIn("<script>x</script>", html)
