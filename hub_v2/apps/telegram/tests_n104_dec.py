"""N-104 (06/12): no Accept button on a plain diplomacy message, lines without content drop out, and the island
notice says how close the island is to the player's own cities."""
from unittest.mock import patch

from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot
from apps.telegram.models import NotificationTemplate
from apps.telegram.services import digests
from apps.telegram.services.notifications import _build_diplomacy_keyboard, notify
from apps.telegram.tests_n104 import SENT_OK, Base

UUID = "12345678-1234-1234-1234-123456789012"


class DiplomacyButtonsTests(Base):
    def _ctx(self, has_actions):
        return {"has_actions": has_actions, "reply_command": f"/r {UUID} <texto>",
                "accept_command": f"/r {UUID} yes", "decline_command": f"/r {UUID} no"}

    def test_a_plain_message_only_offers_reply(self):
        keyboard = _build_diplomacy_keyboard(self._ctx(False))
        texts = [b["text"] for row in keyboard["inline_keyboard"] for b in row]
        self.assertEqual(texts, ["↩️ Responder"])

    def test_a_treaty_keeps_accept_and_decline(self):
        keyboard = _build_diplomacy_keyboard(self._ctx(True))
        texts = [b["text"] for row in keyboard["inline_keyboard"] for b in row]
        self.assertEqual(texts, ["✅ Aceitar", "❌ Recusar", "↩️ Responder"])

    def test_a_line_whose_variables_came_empty_drops_out(self):
        tpl = NotificationTemplate(event_key="diplomacy_message", icon="📨", title_template="De {sender}",
                                   body_template="Tipo: {kind}\nAceitar: <code>{accept_command}</code>\nTexto fixo")
        text = tpl.render(sender="Fulano", kind="Mensagem", accept_command="")
        self.assertIn("Tipo: Mensagem", text)
        self.assertNotIn("Aceitar", text)
        self.assertIn("Texto fixo", text)                    # a line without variables always stays


class IslandNearestTests(Base):
    def setUp(self):
        super().setUp()
        AccountSnapshot.objects.create(account=self.account, game_account=self.alpha, base_snapshot={}, military={},
                                       cities=[{"id": 1, "name": "Atenas", "x": 50, "y": 52}, {"id": 2, "name": "Tebas", "x": 60, "y": 60}])
        AccountSnapshot.objects.create(account=self.account, game_account=self.beta, base_snapshot={}, military={},
                                       cities={"cities": [{"id": 3, "name": "Argos", "x": 51, "y": 50}]})
        other_world = GameAccount.objects.create(account=self.account, lobby_account_id=9, server_id="s1-br",
                                                 server_language="br", server_number=1, name="Longe")
        AccountSnapshot.objects.create(account=self.account, game_account=other_world, base_snapshot={}, military={},
                                       cities=[{"id": 4, "name": "Mesma ilha noutro mundo", "x": 50, "y": 50}])

    def test_the_closest_own_city_in_that_world(self):
        out = digests.island_nearest(self.gamma, "[50:50]")
        self.assertEqual((out["nearest_city"], out["nearest_player"], out["distance"]), ("Argos", "Beta", "1,0"))
        self.assertEqual(out["near_count"], "2")              # Atenas and Argos; Tebas is far, the other world does not count
        self.assertEqual(out["nearest"], "📍 Mais perto: Argos (Beta) · 20min de viagem")
        self.assertEqual(digests.island_nearest(self.gamma, "[51:50]")["nearest"], "📍 Na ilha de Argos (Beta)")

    def test_the_notice_carries_it_and_the_wonder_is_not_said_twice(self):
        self.bot.notify_island_monitor = True
        self.bot.save()
        changes = [{"kind": "new", "owner": "Fulano", "city": "Polis"}]
        with patch("apps.telegram.services.notifications.send_message", return_value=SENT_OK) as send:
            notify(event_key="island_monitor", game_account=self.gamma, account=self.account, title="Mudança na ilha [50:50]",
                   coords="[50:50]", island="Ilha [50:50] — Colosso", resource="Vinho", miracle="Colosso",
                   changes=digests.island_changes_text(changes)[0])
        text = send.call_args.args[1]
        self.assertIn("📍 Mais perto: Argos (Beta) · 20min de viagem", text)
        self.assertIn("Ilha [50:50] — Colosso · Vinho", text)
        self.assertNotIn("Vinho · Colosso", text)
