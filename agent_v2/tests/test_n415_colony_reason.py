"""N-415: a colony the game refuses says why, instead of only "form not found"."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from game_client.actions.colonization import ColonizationPreviewAction  # noqa: E402
from game_client.exceptions import ActionError  # noqa: E402


def answer(citizens=100.0, ships=5, city="city_10", html="", feedback=None):
    data = [["updateGlobalData", {"actionRequest": "segredo", "headerData": {
        "freeTransporters": ships, "currentResources": {"citizens": citizens}, "cityDropdownMenu": {"selectedCity": city}}}]]
    if html:
        data.append(["changeView", ["colonize", html, []]])
    if feedback:
        data.append(["provideFeedback", [{"text": feedback}]])
    return data


class _Client:
    _action_request, _server_url = "segredo", "https://example.invalid/index.php"

    def __init__(self, data):
        self.data = data

    def _request(self, *_args, **_kwargs):
        return self

    def json(self):
        return self.data


class ColonyReasonTests(unittest.TestCase):
    def reason(self, data):
        with self.assertRaises(ActionError) as caught:
            ColonizationPreviewAction(_Client(data)).execute(source_city_id=10, island_id=1, position=8)
        return str(caught.exception)

    def test_missing_citizens(self):
        self.assertIn("1 de 40 cidadãos livres", self.reason(answer(citizens=1.9968)))

    def test_another_city_in_the_header_is_not_blamed(self):
        self.assertNotIn("cidadãos", self.reason(answer(citizens=1, city="city_99")))

    def test_no_ship(self):
        self.assertIn("nenhum barco mercante livre", self.reason(answer(ships="0")))

    def test_the_text_of_the_screen_without_scripts_or_tokens(self):
        said = self.reason(answer(html="<script>var a='segredo'</script><div><p>Precisa de&nbsp;um pal&aacute;cio maior</p></div>"))
        self.assertIn("Precisa de um palácio maior", said)
        self.assertNotIn("segredo", said)

    def test_the_message_of_the_game_comes_first(self):
        self.assertTrue(self.reason(answer(citizens=1, feedback="Posição ocupada")).endswith("Posição ocupada"))

    def test_an_unknown_answer(self):
        for data in ([], {}, [["updateGlobalData", {"headerData": []}]]):
            self.assertIn("a tela veio sem o formulário", self.reason(data))

    def test_the_form_still_opens(self):
        html = '<input type="hidden" name="function" value="startColonization"><input type="hidden" name="cargo_people" value="40">'
        self.assertEqual(ColonizationPreviewAction(_Client(answer(html=html))).execute(10, 1, 8)["cargo_people"], 40)


if __name__ == "__main__":
    unittest.main()
