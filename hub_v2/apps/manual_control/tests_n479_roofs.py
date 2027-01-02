"""N-479: the colour of the roofs -- as the game draws them until the user chooses, for anybody, seen only by who chose it."""
from django.contrib.auth import get_user_model

from apps.manual_control import panel
from apps.manual_control.models import RoofColors

from .tests_n474_panel import _PanelBase


class RoofTests(_PanelBase):
    def roofs(self):
        return self.get("account").json()["roofs"]

    def test_nobody_is_painted_until_chosen(self):
        self.assertEqual(self.roofs(), {})
        self.post("roof", player=f" {self.ga.name} ", color=panel.ROOFS[5])
        self.assertEqual(self.roofs(), {self.ga.name.lower(): panel.ROOFS[5]})
        self.post("roof", player=self.ga.name, color="")
        self.assertEqual(self.roofs(), {})

    def test_anybody_can_be_painted_and_unpainted(self):
        self.post("roof", player="Otávio", color=panel.ROOFS[1])
        self.assertEqual(self.roofs()["otávio"], panel.ROOFS[1])                 # at once, although the account's data is kept for a while
        self.post("roof", player="Otávio", color="")
        self.assertNotIn("otávio", self.roofs())

    def test_only_known_colours_and_only_from_the_panel(self):
        for color in ("red", "#123456", "url(x)", "#7b3fa0;}"):
            self.assertIn("error", self.post("roof", player="Otávio", color=color).json())
        self.assertIn("error", self.post("roof", player=" ", color=panel.ROOFS[0]).json())
        self.assertEqual(self.post("roof", header="", player="Otávio", color=panel.ROOFS[0]).status_code, 403)
        self.assertFalse(RoofColors.objects.exists())

    def test_another_user_does_not_see_it(self):
        other = get_user_model().objects.create_user(username="outro479", email="o479@x.test", password="x")
        RoofColors.objects.create(user=other, server_id=self.ga.server_id, colors={"otávio": panel.ROOFS[2]})
        self.assertNotIn("otávio", self.roofs())

    def test_the_script_and_the_switch(self):
        self.assertIn("__ikabotRoofs", self.get("panel.js").content.decode())
        source = panel.SCRIPT.read_text(encoding="utf-8")
        for color in panel.ROOFS:
            self.assertIn(color, source)                                         # what the hub gives is what the card offers
        self.post("prefs", prefs='{"noroof": 1}')
        self.assertEqual(panel.prefs(self.session)["noroof"], 1)

    def test_the_phone_panel_starts_by_what_was_touched(self):
        source = panel.SCRIPT.read_text(encoding="utf-8")
        self.assertIn("top + here[1]()", source)                                  # N-480: opening the panel does not forget the city or the island
        self.assertIn("picked = last = p", source)
