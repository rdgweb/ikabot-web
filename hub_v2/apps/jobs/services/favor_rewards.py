"""Trocar Favor (N-457): the prizes of the daily tasks' Recompensas tab, and how much favor the shrine needs.

The costs were the same in the accounts seen (31/12/2026). The amounts and the list itself change with the account, so
they come only from its own reading of the tab (base_snapshot["favor_rewards"]); a traded prize recharges for 7 days.
"""
from __future__ import annotations

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from django.templatetags.static import static

FAVOR_LIMIT = 2500
GRACE_COST = 100
BAR_FULL = 1000

GOODS, BLESSINGS, BOOSTS, UNITS = "goods", "blessings", "boosts", "units"
GROUPS = ((GOODS, "Recursos"), (BLESSINGS, "Bênçãos de 1 dia"), (BOOSTS, "Bônus de 1 dia"), (UNITS, "Tropas"))

# key: (group, name, cost, the figure of the game's own tab)
PRIZES = {
    "wood": (GOODS, "Madeira", 120, "game/resources/icon_wood.png"),
    "wine": (GOODS, "Vinho", 150, "game/resources/icon_wine.png"),
    "marble": (GOODS, "Mármore", 150, "game/resources/icon_marble.png"),
    "crystal": (GOODS, "Cristal", 150, "game/resources/icon_glass.png"),
    "sulfur": (GOODS, "Enxofre", 150, "game/resources/icon_sulfur.png"),
    "gold": (GOODS, "Ouro", 250, "game/favor/gold.png"),
    "research": (GOODS, "Pesquisa", 500, "game/favor/research.png"),
    "bless_pan": (BLESSINGS, "Pã", 600, "game/favor/bless_pan.png"),
    "bless_dionysus": (BLESSINGS, "Dionísio", 600, "game/favor/bless_dionysus.png"),
    "bless_tyche": (BLESSINGS, "Tique", 600, "game/favor/bless_tyche.png"),
    "bless_plutus": (BLESSINGS, "Pluto", 600, "game/favor/bless_plutus.png"),
    "bless_theia": (BLESSINGS, "Teia", 600, "game/favor/bless_theia.png"),
    "bless_hephaestus": (BLESSINGS, "Hefesto", 600, "game/favor/bless_hephaestus.png"),
    "boost_wood": (BOOSTS, "Serra a Vapor", 700, "game/premium/resource.png"),
    "boost_wine": (BOOSTS, "Prensa de Vinho", 700, "game/premium/wine.png"),
    "boost_marble": (BOOSTS, "Martelo a Vapor", 700, "game/premium/marble.png"),
    "boost_sulfur": (BOOSTS, "Turbina de Enxofre", 700, "game/premium/sulfur.png"),
    "boost_crystal": (BOOSTS, "Broca de Cristal", 700, "game/premium/crystal.png"),
    "premium": (BOOSTS, "Conta Premium", 800, "game/favor/premium.png"),
    "gold_income": (BOOSTS, "Ouro Aumentado", 1200, "game/favor/gold_income.png"),
}
_DETAIL = {
    "bless_pan": "+20% madeira", "bless_dionysus": "+20% vinho", "bless_tyche": "+20% mármore",
    "bless_plutus": "+20% ouro", "bless_theia": "+20% cristal", "bless_hephaestus": "+20% enxofre",
}
UNIT_PREFIX = "unit_"
BOOST_GOOD = {"boost_wine": 1, "boost_marble": 2, "boost_crystal": 3, "boost_sulfur": 4}   # only works in a city of the good


def parse_order(raw) -> list[str]:
    """The chosen prizes, in the user's order, without repeats or unknown names."""
    out = []
    for key in str(raw or "").split(","):
        key = key.strip()
        if key and key not in out and (key in PRIZES or key.startswith(UNIT_PREFIX)):
            out.append(key)
    return out


def shrine_need(cities) -> tuple[int, int]:
    """(grace of every god in use, the same plus what their bars still lack). A god is in use when it has grace or a
    bar; without a shrine reading both are 0."""
    grace = bars = 0
    for city in cities or []:
        gods = ((city or {}).get("shrine_state") or {}).get("gods") or {} if isinstance(city, dict) else {}
        for god in gods.values():
            progress = int((god or {}).get("progress") or 0)
            if progress <= 0 and int((god or {}).get("grace_seconds") or 0) <= 0:
                continue
            grace += GRACE_COST
            bars += max(0, BAR_FULL - progress)
    return grace, grace + bars


def _wait(seen: dict) -> int:
    """Seconds until a recharging prize comes back."""
    at = parse_datetime(str(seen.get("ready_at") or ""))
    return max(0, int((at - timezone.now()).total_seconds())) if at and at.tzinfo else 0


def form_context(snapshot, cities, order) -> dict:
    base = (getattr(snapshot, "base_snapshot", None) or {}) if snapshot else {}
    read = {str(p.get("key")): p for p in (base.get("favor_rewards") or {}).get("prizes") or [] if isinstance(p, dict)}
    own = [c for c in (getattr(snapshot, "cities", None) or cities or []) if isinstance(c, dict)]
    grace, need = shrine_need(own)
    goods = {int(c.get("produced_tradegood") or c.get("tradegood") or 0) for c in own}
    prizes = []
    for key, (group, name, cost, image) in PRIZES.items():
        if read and key not in read:
            continue
        seen = read.get(key) or {}
        prizes.append({
            "key": key, "group": group, "name": name, "cost": int(seen.get("cost") or cost),
            "amount": int(seen.get("amount") or 0) if group == GOODS else 0, "detail": _DETAIL.get(key, ""),
            "image": static(image),
            "wait": _wait(seen), "no_city": key in BOOST_GOOD and BOOST_GOOD[key] not in goods,
        })
    for key, seen in read.items():
        if key.startswith(UNIT_PREFIX):
            from core.catalogs import get_unit_info

            prizes.append({"key": key, "group": UNITS, "name": seen.get("name") or key, "cost": int(seen.get("cost") or 0),
                           "amount": int(seen.get("amount") or 0), "detail": "", "wait": _wait(seen), "no_city": False,
                           "image": static(get_unit_info(str(seen.get("name") or ""))["icon"])})
    return {
        "prizes": prizes,
        "groups": [{"key": key, "name": name} for key, name in GROUPS if any(p["group"] == key for p in prizes)],
        "read": bool(read),
        # a shrine whose gods were never read: the agent reads it before spending, so no number is shown here
        "shrine_unread": not grace and any(isinstance(b, dict) and b.get("building") == "shrineOfOlympus"
                                           for c in own for b in c.get("buildings") or []),
        "order": parse_order(order),
        "favor": int(base.get("current_favor") or 0),
        "limit": int((base.get("daily_login_state") or {}).get("favor_limit") or FAVOR_LIMIT),
        "grace": grace,
        "need": need,
    }


WINE_SHORT_HOURS = 24
WINE_COVER_HOURS = 72
_STOCK = {"wood": "resource", "wine": "1", "marble": "2", "crystal": "3", "sulfur": "4"}


def lacking(game_account_id) -> dict[str, dict[str, int]]:
    """{city_id: {good: amount}} still missing: the works' reservations, the Workshop's crystal and the cities whose
    wine ends within a day. What is already on its way does not count as missing."""
    from django.db.models import Sum

    from apps.game.models import AccountSnapshot
    from apps.game.services.workshop import workshop_reservations
    from apps.jobs.models import ConstructionResourceReservation

    out: dict[str, dict[str, int]] = {}
    for row in (ConstructionResourceReservation.objects.filter(game_account_id=game_account_id, status="active")
                .values("city_id", "resource").annotate(total=Sum("shortfall_amount"))):
        good = "crystal" if row["resource"] == "glas" else str(row["resource"])
        if good in _STOCK and int(row["total"] or 0) > 0:
            out.setdefault(str(row["city_id"]), {})[good] = int(row["total"])
    snapshot = AccountSnapshot.objects.filter(game_account_id=game_account_id).first()
    workshop = workshop_reservations([game_account_id]).get(str(game_account_id), {})
    for city in (snapshot.cities or []) if snapshot else []:
        if not isinstance(city, dict):
            continue
        city_id, stock = str(city.get("id") or ""), city.get("current_resources") or {}
        need = out.get(city_id, {})
        crystal = int((workshop.get(city_id) or {}).get("crystal") or 0) - int(float(stock.get("3") or 0))
        if crystal > 0:
            need["crystal"] = need.get("crystal", 0) + crystal
        spend, wine = int(float(city.get("wine_consumption") or 0)), int(float(stock.get("1") or 0))
        if int(city.get("produced_tradegood") or city.get("tradegood") or 0) == 1:
            spend -= int(float(city.get("tradegood_production_per_hour") or 0))
        if spend > 0 and wine < spend * WINE_SHORT_HOURS:
            need["wine"] = need.get("wine", 0) + spend * WINE_COVER_HOURS - wine
        coming = city.get("incoming_resources") if isinstance(city.get("incoming_resources"), dict) else {}
        need = {good: left for good, amount in need.items() if (left := amount - int(float(coming.get(good) or 0))) > 0}
        if need:
            out[city_id] = need
        else:
            out.pop(city_id, None)
    return out
