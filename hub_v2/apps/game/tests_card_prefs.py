"""N-274: each user orders and styles the account cards of the Painel do Jogo; their images are files in the persistent
media folder, re-encoded by the hub and served only to their owner."""
import io
import json
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from apps.accounts.models import Account, GameAccount, Node
from apps.game.models import AccountSnapshot, CardImage, DashboardCardPref
from apps.game.services import card_prefs
from apps.orgs.models import Membership, Organization


def _png(size=(40, 20), color=(200, 30, 30)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


class CardPrefsTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.org = Organization.objects.create(name="Org", slug="org")
        self.user = get_user_model()(username="dono")
        self.user._own_organization = True
        self.user.set_password("x")
        self.user.save()
        Membership.objects.create(organization=self.org, user=self.user, role="owner")
        node = Node.objects.create(name="srv-01", organization=self.org, transport="https")
        lobby = Account.objects.create(node=node, label="rdg", email="rdg@example.com", password_enc="x", organization=self.org)
        self.gas = []
        for n in range(3):
            ga = GameAccount.objects.create(account=lobby, lobby_account_id=n + 1, server_id="s1-br", name=f"J{n}",
                                            server_language="br", server_number=1)
            AccountSnapshot.objects.create(account=lobby, game_account=ga, cities=[], base_snapshot={"gold": 10})
            self.gas.append(ga)
        self.client.force_login(self.user)

    def test_settings_are_checked(self):
        s = card_prefs.clean_settings({"display_name": "  Minha   conta  ", "tag": "x" * 50, "accent": "red",
                                       "indicators": ["gold", "nope"], "default_tab": "military", "density": "compact",
                                       "theme": "military", "background": "image", "animation": "embers", "intensity": 500,
                                       "color1": "#zzzzzz"})
        self.assertEqual((s["display_name"], len(s["tag"]), s["accent"], s["indicators"]), ("Minha conta", 20, "", ["gold"]))
        self.assertEqual((s["default_tab"], s["density"], s["theme"], s["intensity"], s["color1"]),
                         ("military", "compact", "military", 100, card_prefs.DEFAULTS["color1"]))

    def test_the_order_is_kept_per_user(self):
        ids = [str(self.gas[2].pk), str(self.gas[0].pk), str(self.gas[1].pk)]
        r = self.client.post("/game/cards/order/", {"ids[]": ids})
        self.assertEqual(r.json()["saved"], 3)
        cards = card_prefs.apply([{"game_account_id": ga.pk} for ga in self.gas], self.user)
        self.assertEqual([str(c["game_account_id"]) for c in cards], ids)
        other = get_user_model().objects.create_user(username="outro", password="x")
        self.assertEqual([c["game_account_id"] for c in card_prefs.apply([{"game_account_id": ga.pk} for ga in self.gas], other)],
                         [ga.pk for ga in self.gas])

    def test_an_image_is_reencoded_kept_and_only_its_owner_sees_it(self):
        r = self.client.post("/game/cards/images/", {"image": SimpleUploadedFile("f.png", _png((3000, 1000)), "image/png")})
        data = r.json()
        self.assertTrue(data["ok"], data)
        image = CardImage.objects.get(pk=data["id"])
        self.assertLessEqual(max(image.width, image.height), card_prefs.MAX_SIDE)
        self.assertTrue(image.path.endswith(".jpg"))
        served = self.client.get(data["url"])
        self.assertEqual((served.status_code, served["Content-Type"]), (200, "image/jpeg"))
        self.assertTrue(b"".join(served.streaming_content).startswith(b"\xff\xd8\xff"))
        # not an image
        bad = self.client.post("/game/cards/images/", {"image": SimpleUploadedFile("x.png", b"<?php echo 1; ?>", "image/png")})
        self.assertEqual(bad.status_code, 400)
        # another user does not see it, nor can use or delete it
        other = get_user_model().objects.create_user(username="outro", password="x")
        self.client.force_login(other)
        self.assertIn(self.client.get(data["url"]).status_code, (403, 404))
        self.assertIn(self.client.post(f"/game/cards/images/{image.pk}/delete/").status_code, (403, 404))
        self.assertTrue(CardImage.objects.filter(pk=image.pk).exists())
        self.client.force_login(self.user)
        # used by a card, then deleted: the card goes back to no image
        saved = self.client.post(f"/game/cards/{self.gas[0].pk}/prefs/",
                                 {"settings": json.dumps({"background": "image", "theme": "classic"}), "image": str(image.pk)}).json()
        self.assertEqual(saved["image_id"], str(image.pk))
        self.client.post(f"/game/cards/images/{image.pk}/delete/")
        self.assertFalse(CardImage.objects.filter(pk=image.pk).exists())
        self.assertIsNone(DashboardCardPref.objects.get(user=self.user, game_account=self.gas[0]).image)

    def test_prefs_save_and_reset(self):
        url = f"/game/cards/{self.gas[1].pk}/prefs/"
        data = self.client.post(url, {"settings": json.dumps({"display_name": "Principal", "tag": "Pirataria",
                                                              "accent": "#4f86b9", "collapsed": True})}).json()
        self.assertEqual((data["settings"]["display_name"], data["settings"]["tag"], data["settings"]["collapsed"]),
                         ("Principal", "Pirataria", True))
        page = self.client.get("/game/").content.decode()
        self.assertIn("Principal", page)
        self.assertIn('data-gc="tag"', page)
        self.assertIn("gc-handle", page)
        self.assertIn("Personalizar conta", page)
        reset = self.client.post(url, {"reset": "1"}).json()
        self.assertEqual(reset["settings"], card_prefs.clean_settings({}))


class CardEffectStaysInsideTests(TestCase):
    def test_the_moving_gleam_is_inside_the_clipped_layer(self):
        """N-416: the layer itself sliding past the card made the page wider, and a phone zoomed out and in."""
        import re
        from pathlib import Path

        css = (Path(__file__).parent / "templates/game/partials/card_customizer.html").read_text(encoding="utf-8")
        users = re.findall(r"([^{}]+)\{[^{}]*animation:[^;}]*gc-shine", css)
        self.assertEqual(len(users), 1)
        self.assertTrue(users[0].strip().endswith("> .gc-fx::before"))
        self.assertRegex(css, r"\.gc-fx \{[^}]*overflow: hidden")
