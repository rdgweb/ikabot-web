import re

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

from apps.users.models import UserProfile
from core import themes


class ThemeSheetTests(SimpleTestCase):
    def test_a_fixed_colour_becomes_a_variable_that_falls_back_to_itself(self):
        source = '<p style="color:#5a4a2f; background: {% if a %}#fff{% else %}rgba(201,156,78,.14){% endif %}">#abcdef</p>'
        once = themes.convert(source)
        self.assertIn("color:var(--t-5a4a2f, #5a4a2f)", once)
        self.assertIn("{% if a %}var(--b-ffffff, #fff){% else %}var(--b-c99c4e-140, rgba(201,156,78,.14)){% endif %}", once)
        self.assertIn(">#abcdef<", once)
        self.assertEqual(themes.convert(once), once)

    def test_white_text_and_marked_lines_are_left_alone(self):
        for source in ("a{color:#fff}", "a{background:#123456} /* theme:keep */"):
            self.assertEqual(themes.convert(source), source)

    def test_the_published_sheet_is_the_one_the_palettes_make(self):
        published = themes.THEMES_CSS.read_text(encoding="utf-8")
        self.assertEqual(published, themes.stylesheet(), "rode: python manage.py build_themes --convert")

    def test_every_theme_defines_the_same_colours(self):
        text = themes.THEMES_CSS.read_text(encoding="utf-8")
        names = [set(re.findall(r"--[btls]-[0-9a-f]{6}(?:-\d+)?(?=:)", re.search(rf"html\.ik-theme-{t.key}\{{([^}}]*)\}}", text)[1])) for t in themes.THEMES]
        self.assertGreater(len(names[0]), 300)
        self.assertTrue(all(n == names[0] for n in names))


class ThemeChoiceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("tema", "tema@example.com", "senha-de-teste-411")
        self.client.force_login(self.user)

    def test_the_official_look_loads_nothing_more(self):
        body = self.client.get("/conta/?tab=preferences").content.decode()
        self.assertNotIn("themes.css", body)
        self.assertNotIn("ik-themed", body)

    def test_choosing_and_going_back(self):
        self.client.post("/conta/", {"action": "theme", "theme": "tecno"})
        body = self.client.get("/conta/?tab=preferences").content.decode()
        self.assertIn('class="ik-themed ik-theme-tecno"', body)
        self.assertIn("css/themes.css", body)
        self.client.post("/conta/", {"action": "theme", "theme": ""})
        self.assertEqual(UserProfile.objects.get(user=self.user).theme, "")

    def test_an_unknown_theme_is_refused(self):
        self.assertEqual(self.client.post("/conta/", {"action": "theme", "theme": "x"}).status_code, 404)
        self.assertFalse(UserProfile.objects.filter(user=self.user).exclude(theme="").exists())
