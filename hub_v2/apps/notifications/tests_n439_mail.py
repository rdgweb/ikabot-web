"""N-439: every e-mail leaves in one look, with the person's name, and only this site's addresses become a button."""
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from .mail import blocks_of, send_mail


@override_settings(SITE_URL="https://site.example", EMAIL_READY=True)
class MailLookTests(TestCase):
    def html(self, *args, **kwargs):
        send_mail("Assunto", *args, None, ["a@example.com"], **kwargs)
        message = mail.outbox[-1]
        return message.body, message.alternatives[0][0]

    def test_greets_the_person_and_shows_the_facts_and_the_button(self):
        user = get_user_model().objects.create_user("rodrigo", "a@example.com", "x")
        text, html = self.html("Bem-vindo.\n\n• Personagens: 5\n• Plano: Teste\n\nVer o plano:\nhttps://site.example/plano/", user=user,
                               organization="Mar")
        self.assertIn("Olá, rodrigo!", text)
        for piece in ("Olá, rodrigo!", ">Personagens<", ">5<", 'href="https://site.example/plano/"', ">Ver o plano<", "Organização Mar"):
            self.assertIn(piece, html)

    def test_a_foreign_address_never_becomes_a_button(self):
        for address in ("https://golpe.example/x", "https://site.example.golpe.example/", "https://site.example@golpe.example/",
                        "http://site.example/", "javascript:alert(1)"):
            _, html = self.html(f"Entrar:\n{address}")
            self.assertNotIn(f'href="{address}"', html)

    def test_what_people_write_is_escaped(self):
        text, html = self.html("<img src=x onerror=1>", name="<b>x</b>", organization="<script>1</script>", title="<i>t</i>")
        for piece in ("<img src=x", "<b>x</b>", "<script>1", "<i>t</i>"):
            self.assertNotIn(piece, html)

    def test_a_subject_with_a_line_break_still_goes(self):
        send_mail("Convite\r\nBcc: x@example.com", "Oi", None, ["a@example.com"])
        self.assertEqual(mail.outbox[-1].subject, "Convite Bcc: x@example.com")
        self.assertEqual(mail.outbox[-1].recipients(), ["a@example.com"])

    def test_english(self):
        text, html = self.html("Hi", name="ana", lang="en")
        self.assertIn("Hello, ana!", html)
        self.assertIn('lang="en"', html)

    def test_without_a_site_there_is_no_broken_link(self):
        with override_settings(SITE_URL="", HUB_PUBLIC_URL=""):
            _, html = self.html("Oi")
        self.assertNotIn("href=", html)


class MailBlocksTests(SimpleTestCase):
    def test_text_before_the_label_stays_a_paragraph(self):
        kinds = [(b["kind"], b.get("text") or b.get("label")) for b in blocks_of("Frase.\nAbrir:\nhttps://s.example/a", "https://s.example", "Ver")]
        self.assertEqual(kinds, [("text", "Frase."), ("button", "Abrir")])

    def test_no_sender_goes_around_the_shared_look(self):
        root = Path(__file__).resolve().parents[1]
        around = [str(path.relative_to(root)) for path in root.rglob("*.py")
                  if not path.name.startswith("test") and "django.core.mail" in path.read_text(encoding="utf-8")
                  and path.parts[-2:] != ("notifications", "mail.py")]
        self.assertEqual(around, [])
