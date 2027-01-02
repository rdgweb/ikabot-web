import unittest


class AnswerTests(unittest.TestCase):
    """What the colony screen and the fortress without its numbers tell (N-467, N-468)."""

    def test_what_came_instead(self):
        from game_client.actions.colonization import _source_stock
        from game_client.actions.piracy import _what_came

        self.assertEqual(_what_came("", [["provideFeedback", [{"text": "Edifício em construção"}]]]), "Edifício em construção")
        self.assertEqual(_what_came('{"js_captchaImage": 1}', [["updateTemplateData", {}]]), "o jogo pediu a imagem de verificação")
        self.assertEqual(_what_came("", [["updateGlobalData", {}], ["changeView", ["city", "<p></p>"]]]), "abriu a tela city")
        self.assertEqual((_what_came("", [["updateGlobalData", {}]]), _what_came("", [])), ("recebido: updateGlobalData", "resposta vazia"))
        header = {"gold": "45000100.25", "cityDropdownMenu": {"selectedCity": "city_101"}, "currentResources": {"resource": "1316", "2": 857}}
        page = [["updateGlobalData", {"headerData": header}]]
        self.assertEqual(_source_stock(page, "101"), {"gold": 45000100, "wood": 1316, "marble": 857})
        self.assertEqual(_source_stock(page, "202"), {"gold": 45000100})          # the header of another town says nothing of this one

    def test_the_state_says_what_came(self):
        import types

        from game_client.actions.piracy import PiracyStateAction
        from game_client.exceptions import FortressUnread

        page = [["updateGlobalData", {"actionRequest": "abc"}], ["changeView", ["city", ""]]]
        client = types.SimpleNamespace(_action_request="old", _server_url="", _request=lambda *a, **k: types.SimpleNamespace(text="", json=lambda: page))
        with self.assertRaises(FortressUnread) as raised:
            PiracyStateAction(client).execute("101")
        self.assertEqual((raised.exception.came, client._action_request), ("abriu a tela city", "abc"))
