"""N-406: PR 10, first part -- names as the game writes them, each user's time zone, IkaHub on every page."""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone

from apps.accounts.avatars import gallery
from apps.billing import services as billing
from apps.jobs.services.log_format import _building
from apps.market.balance import why
from apps.market.models import InternalMarketOrder
from core.catalogs import BUILDING_CATALOG, FORMER_BUILDING_NAMES
from core.middleware import BrowserTimezoneMiddleware


@override_settings(TIME_ZONE="America/Cuiaba")
class BrowserTimeZoneTests(SimpleTestCase):
    NOON = datetime(2026, 12, 22, 16, 0, tzinfo=dt_timezone.utc)

    def _hour(self, path="/jobs/", cookie=None):
        seen = {}

        def view(request):
            seen["hour"] = timezone.localtime(self.NOON).hour
            return HttpResponse("ok")
        request = RequestFactory().get(path)
        if cookie is not None:
            request.COOKIES["ikahub_tz"] = cookie
        BrowserTimezoneMiddleware(view)(request)
        self.assertEqual(timezone.localtime(self.NOON).hour, 12)      # nothing leaks into the next request
        return seen["hour"]

    def test_the_device_zone_applies_only_with_a_real_name(self):
        self.assertEqual(self._hour(), 12)
        self.assertEqual(self._hour(cookie="America/Sao_Paulo"), 13)
        self.assertEqual(self._hour(cookie="Europe/Lisbon"), 16)
        for bad in ("", "America", "../etc/passwd", "Marte/Base", "x" * 500, "America/Sao_Paulo\x00"):
            self.assertEqual(self._hour(cookie=bad), 12, bad)

    def test_deadlines_and_the_agent_stay_in_the_hub_zone(self):
        for path in ("/organizacao/plano/", "/sistema/organizacoes/", "/settings/", "/django-admin/", "/api/agent/x/"):
            self.assertEqual(self._hour(path, "America/Sao_Paulo"), 12, path)

    def test_a_renewal_never_gains_a_day_in_another_zone(self):
        until = billing._end_of(date(2026, 12, 22))
        for zone in ("America/Sao_Paulo", "Europe/Lisbon", "Pacific/Kiritimati", "Pacific/Pago_Pago"):
            with timezone.override(ZoneInfo(zone)):
                self.assertEqual(billing.local(until).date(), date(2026, 12, 22), zone)
                self.assertEqual(billing._end_of(date(2026, 12, 22)), until, zone)
        self.assertEqual(until.astimezone(dt_timezone.utc) - timedelta(hours=4), datetime(2026, 12, 22, 23, 59, 59, tzinfo=dt_timezone.utc))


class GameNamesTests(SimpleTestCase):
    def test_names_as_the_city_page_of_the_game(self):
        read = {"townHall": "Câmara Municipal", "tavern": "Taberna", "safehouse": "Espionagem", "vineyard": "Caves de Vinho",
                "architect": "Atelier de Arquitetura", "workshop": "Oficina", "pirateFortress": "Fortaleza dos Piratas",
                "chronosForge": "Forja de Cronos", "forester": "Guarda Florestal", "port": "Porto Mercantil",
                "wall": "Muralha da cidade", "optician": "Oculista", "carpentering": "Carpintaria"}
        self.assertEqual({code: BUILDING_CATALOG[code]["name"] for code in read}, read)

    def test_what_was_saved_with_the_old_name_keeps_its_building(self):
        for old, code in FORMER_BUILDING_NAMES.items():
            info = BUILDING_CATALOG[code]
            order = InternalMarketOrder(reason_detail=f"Tribunal | {old} | missing wood=10 for level 3")
            self.assertEqual(why(order)["icon"], f"game/buildings/{info['icon']}", old)
            self.assertEqual(_building(old), (info["name"], f"game/buildings/{info['icon']}"), old)

    def test_the_gallery_speaks_portuguese(self):
        labels = {item["path"].rsplit("/", 1)[1]: item["label"] for item in gallery()}
        self.assertEqual(labels["safehouse.png"], "Espionagem")
        self.assertEqual(labels["ariete.png"], "Aríete")
        self.assertEqual(labels["hephaestus.png"], "Hefesto")
        self.assertEqual(labels["classico_dama_da_mascara.png"], "Clássico: Dama da Máscara")
        self.assertFalse([l for l in labels.values() if "_" in l or "ikabot" in l.lower()])
