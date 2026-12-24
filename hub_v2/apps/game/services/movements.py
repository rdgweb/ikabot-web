"""N-294 (issue #7): the account's movements for the panel's Movimentos tab.

The agent keeps on AccountSnapshot.movements the military advisor's list (movement_details), read by the Attack Alert
(701) on each of its rounds, by the Movimentos action (38) for accounts without it, or by a one-off reading (13).
Here it becomes three groups: hostile (attacks and pirate raids), transports, and troops and fleets.
"""
from __future__ import annotations

import re

from django.utils import timezone

from core.catalogs import UNIT_ICON_MAP

RESOURCES = {
    "wood": ("Madeira", "game/resources/icon_wood.png"),
    "wine": ("Vinho", "game/resources/icon_wine.png"),
    "marble": ("Mármore", "game/resources/icon_marble.png"),
    "glass": ("Cristal", "game/resources/icon_glass.png"),
    "crystal": ("Cristal", "game/resources/icon_glass.png"),
    "sulfur": ("Enxofre", "game/resources/icon_sulfur.png"),
    "gold": ("Ouro", "game/resources/icon_gold.png"),
}
RESOURCE_ORDER = ("wood", "wine", "marble", "glass", "crystal", "sulfur", "gold")

# the game's css class of a ship (ship_<key>) -> (name, picture)
SHIPS = {
    "transport": ("Barco mercante", "game/units/barco_mercante.png"),
    "freighter": ("Cargueiro", "game/units/cargueiro.png"),
    "ram": ("Navio Aríete", "game/units/trieme.png"),
    "ballista": ("Barco Balista", "game/units/Barco Balista.png"),
    "flamethrower": ("Lança-Chamas", "game/units/lancachamas.png"),
    "catapult": ("Barco Catapulta", "game/units/barcocatapulta.png"),
    "mortar": ("Barco Morteiro", "game/units/barcomorteiro.png"),
    "submarine": ("Submergível", "game/units/Submergível.png"),
    "paddlespeedship": ("Lancha Rápida", "game/units/Lancha Rápida.png"),
    "tender": ("Navio Tender", "game/units/barcoreparador.png"),
    "rocketship": ("Lança-Foguetes", "game/units/Lança-Foguetes.png"),
    "steamboat": ("Aríete a Vapor", "game/units/Aríete a Vapor.png"),
    "ballooncarrier": ("Porta-balões", "game/units/Porta-balões.png"),
}
MERCHANT_SHIPS = ("transport", "freighter")

# the game's css class of a troop -> (name, picture); "s303" style ids go through UNIT_ICON_MAP
TROOPS = {
    "phalanx": ("Hoplita", "game/units/hoplita.png"),
    "hoplite": ("Hoplita", "game/units/hoplita.png"),
    "swordsman": ("Espadachim", "game/units/espadachim.png"),
    "slinger": ("Fundeiro", "game/units/fundeiro.png"),
    "archer": ("Arqueiro", "game/units/arqueiro.png"),
    "spearman": ("Lanceiro", "game/units/lanceiro.png"),
    "marksman": ("Carabineiro", "game/units/atirador.png"),
    "ram": ("Aríete", "game/units/ariete.png"),
    "catapult": ("Catapulta", "game/units/catapulta.png"),
    "mortar": ("Morteiro", "game/units/morteiro.png"),
    "gyrocopter": ("Girocóptero", "game/units/girocoptero.png"),
    "bombardier": ("Balão-Bombardeiro", "game/units/balao.png"),
    "steamgiant": ("Gigante a Vapor", "game/units/gigante.png"),
    "cook": ("Cozinheiro", "game/units/cozinheiro.png"),
    "medic": ("Médico", "game/units/medico.png"),
    "spartan": ("Espartano", "game/units/Espartano.png"),
}

# mission key -> (label, bootstrap icon); the game's own text is kept when the key is unknown
MISSIONS = {
    "transport": ("Transportar", "bi-box-seam"),
    "trade": ("Comércio", "bi-shop"),
    "deployarmy": ("Posicionar tropas", "bi-flag"),
    "deployfleet": ("Posicionar frota", "bi-water"),
    "plunder": ("Saquear", "bi-fire"),
    "blockade": ("Bloqueio", "bi-sign-stop"),
    "occupy": ("Ocupar", "bi-flag-fill"),
    "defend": ("Defender", "bi-shield"),
    "defend_port": ("Defender o porto", "bi-shield"),
    "piracyraid": ("Assalto pirata", "bi-flag-fill"),
}
PIRATE_HINTS = ("pira", "raid")


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _key(css: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(css or "").lower())


def _ship(key: str, amount: int) -> dict:
    name, image = SHIPS.get(_key(key), (key, "game/units/trieme.png"))
    return {"key": key, "name": name, "image": image, "amount": amount}


def _troop(key: str, amount: int) -> dict:
    found = TROOPS.get(_key(key))
    if not found:
        image = UNIT_ICON_MAP.get(key) or UNIT_ICON_MAP.get(key.split()[-1] if key else "") or "game/units/hoplita.png"
        found = (key, image)
    return {"key": key, "name": found[0], "image": found[1], "amount": amount}


def _place(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {"name": str(raw.get("name") or "?"), "player": str(raw.get("avatarName") or ""),
            "city_id": str(raw.get("cityId") or ""), "island_id": str(raw.get("islandId") or "")}


def _state(text: str, returning: bool) -> tuple[str, str]:
    """The game writes "Transportar (em curso)", "Transportar (A carregar)"... -> (label, tone)."""
    match = re.search(r"\(([^)]+)\)", text or "")
    inner = (match.group(1).strip() if match else "")
    low = inner.lower()
    if "carreg" in low or "loading" in low:
        return ("Carregando" if returning else inner), "load"
    if returning:
        return "Voltando", "back"
    return (inner or "A caminho"), "go"


def _mission(item: dict) -> tuple[str, str, str]:
    """(kind key, label, icon)."""
    key = _key(item.get("mission_key") or item.get("mission"))
    icon_class = _key(item.get("mission"))
    text = str(item.get("mission_text") or "")
    base_text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    if any(hint in icon_class for hint in PIRATE_HINTS) or base_text.lower().startswith(("assalto", "pirat")):
        return "piracyraid", "Assalto pirata", "bi-flag-fill"
    for candidate in (key, icon_class):
        if candidate in MISSIONS:
            label, icon = MISSIONS[candidate]
            return candidate, base_text or label, icon
    return key or icon_class, base_text or "Movimento", "bi-arrow-left-right"


def account_movements(movements: dict | None, own_city_ids=(), now=None) -> dict:
    """{"read_at", "hostile", "transports", "military", "cargo", "ships_moving", "count", "by_city"}."""
    data = movements if isinstance(movements, dict) else {}
    moment = int((now or timezone.now()).timestamp())
    read_at = _int(data.get("captured_at"))
    # eventTime is on the game's clock: shift it to ours by the difference seen at the reading
    offset = (_int(data.get("time_now")) - read_at) if read_at and _int(data.get("time_now")) else 0
    own = {str(city_id) for city_id in own_city_ids or []}

    hostile, transports, military = [], [], []
    cargo_total: dict[str, int] = {}
    by_city: dict[str, dict] = {}
    for item in data.get("movement_details") or []:
        if not isinstance(item, dict) or not item.get("event_time"):
            continue
        arrives_at = _int(item.get("event_time")) - offset
        left = arrives_at - moment
        kind, label, icon = _mission(item)
        returning = bool(item.get("is_returning"))
        state, tone = _state(str(item.get("mission_text") or ""), returning)
        if kind == "plunder" and tone == "load":
            state = "Carregando"
        sailed = False
        if left <= 0:
            if tone != "load":
                continue                              # it landed after the reading: no longer on its way
            # while loading, the game's time is the end of the loading, not the arrival: past it, the ships sailed and
            # the arrival comes with the next reading
            sailed, state, tone, arrives_at, left = True, "Zarpou", "go", 0, 0
            if kind == "plunder":
                state = "Aguardando leitura"
        ships = [_ship(k, _int(v)) for k, v in (item.get("fleet") or {}).items() if _int(v) > 0]
        troops = [_troop(k, _int(v)) for k, v in (item.get("troops") or {}).items() if _int(v) > 0]
        cargo = [{"key": k, "name": RESOURCES.get(k, (k, ""))[0], "image": RESOURCES.get(k, ("", "game/resources/icon_wood.png"))[1],
                  "amount": _int(v)} for k, v in sorted((item.get("cargo") or {}).items(),
                  key=lambda kv: RESOURCE_ORDER.index(kv[0]) if kv[0] in RESOURCE_ORDER else 99) if _int(v) > 0]
        origin, target = _place(item.get("origin")), _place(item.get("target"))
        row = {
            "id": str(item.get("event_id") or ""), "kind": kind, "label": label, "icon": icon, "state": state, "tone": tone,
            "returning": returning, "origin": origin, "target": target, "arrives_at": arrives_at, "left": left,
            "loot_incoming": (kind == "plunder" and returning and item.get("is_own") is True
                              and origin["city_id"] in own and tone != "load" and not sailed and bool(cargo)),
            "ships": ships, "troops": troops, "cargo": cargo, "cargo_total": sum(c["amount"] for c in cargo),
            "ship_count": sum(s["amount"] for s in ships) or _int(item.get("fleet_amount")),
            "troop_count": sum(t["amount"] for t in troops) or _int(item.get("army_amount")),
            "pirate": kind == "piracyraid",
            "sailed": sailed, "loading": tone == "load" or sailed,
        }
        if item.get("is_hostile"):
            hostile.append(row)
            bucket = by_city.setdefault(target["city_id"], {"in": 0, "out": 0, "hostile": 0, "next": 0})
            bucket["hostile"] += 1
            bucket["next"] = min(bucket["next"] or arrives_at, arrives_at)
            continue
        carries = kind != "plunder" and bool(cargo) and all(s["key"] in MERCHANT_SHIPS for s in ships) and not troops
        (transports if carries or (kind in ("transport", "trade") and not troops) else military).append(row)
        if not returning:
            for res in cargo:
                cargo_total[res["key"]] = cargo_total.get(res["key"], 0) + res["amount"]
        to_city = origin["city_id"] if returning else target["city_id"]
        from_city = target["city_id"] if returning else origin["city_id"]
        if to_city in own:
            bucket = by_city.setdefault(to_city, {"in": 0, "out": 0, "hostile": 0, "next": 0})
            bucket["in"] += 1
            if not row["loading"]:
                bucket["next"] = min(bucket["next"] or arrives_at, arrives_at)
        if from_city in own and not returning:
            by_city.setdefault(from_city, {"in": 0, "out": 0, "hostile": 0, "next": 0})["out"] += 1

    for rows in (hostile, transports, military):
        rows.sort(key=lambda row: row["arrives_at"])
    merchant = sum(s["amount"] for row in transports + military for s in row["ships"] if s["key"] == "transport")
    freighters = sum(s["amount"] for row in transports + military for s in row["ships"] if s["key"] == "freighter")
    return {
        "read_at": read_at,
        "read_by": str(data.get("read_by") or ""),
        "has_reading": bool(read_at),
        "hostile": hostile,
        "pirates": sum(1 for row in hostile if row["pirate"]),
        "attacks": sum(1 for row in hostile if not row["pirate"]),
        "transports": transports,
        "military": military,
        "count": len(hostile) + len(transports) + len(military),
        "merchant_moving": merchant,
        "freighters_moving": freighters,
        "cargo": [{"key": k, "name": RESOURCES.get(k, (k, ""))[0], "image": RESOURCES.get(k, ("", ""))[1], "amount": v}
                  for k, v in sorted(cargo_total.items(), key=lambda kv: RESOURCE_ORDER.index(kv[0]) if kv[0] in RESOURCE_ORDER else 99)],
        "cargo_total": sum(cargo_total.values()),
        "by_city": by_city,
    }


def link_hostile_players(moves: dict, server_id: str) -> None:
    """The attacker's name opens his page in Inteligência, and his city the city page, when the latest dump of the
    same world has him; otherwise they stay plain text."""
    rows = [row for row in moves.get("hostile") or [] if not row["pirate"] and row["origin"]["player"]]
    if not rows or not server_id:
        return
    from urllib.parse import urlencode

    from django.urls import reverse

    from apps.worldintel.models import WorldDumpCity
    from apps.worldintel.services.shared_map import in_use

    dump = in_use(server_id)
    if not dump:
        return
    names = {row["origin"]["player"] for row in rows}
    cities = {row["origin"]["city_id"] for row in rows if row["origin"]["city_id"]}
    found = {}
    for owner_name, owner_id, city_id in (WorldDumpCity.objects.filter(dump=dump, owner_name__in=names)
                                          .values_list("owner_name", "owner_id", "game_city_id")):
        found.setdefault(owner_name, {"owner_id": owner_id, "cities": set()})["cities"].add(str(city_id))
    for row in rows:
        player = found.get(row["origin"]["player"])
        if not player:
            continue
        query = {"dump": str(dump.pk), "owner_name": row["origin"]["player"]}
        if player["owner_id"]:
            query["owner_id"] = player["owner_id"]
        row["player_url"] = f"{reverse('worldintel:player-detail')}?{urlencode(query)}"
        if row["origin"]["city_id"] in player["cities"] and row["origin"]["city_id"] in cities:
            row["city_url"] = f"{reverse('worldintel:city-detail')}?{urlencode({'city_id': row['origin']['city_id'], 'dump': str(dump.pk)})}"


# the reading's resource keys -> the panel's resource columns
PANEL_RESOURCE = {"wood": "wood", "wine": "wine", "marble": "marble", "glass": "crystal", "crystal": "crystal", "sulfur": "sulfur"}


def movement_routes(moves: dict) -> dict:
    """{city id: {resource: [{"from_name", "amount", "arrival_ts"}]}} — the cargo on its way to each city, in the shape
    of the panel's resource cell (the "↑" under the stock and the list in its tooltip)."""
    out: dict = {}
    seen = set()
    routes = list(moves.get("transports") or [])
    for row in moves.get("military") or []:
        if row.get("loot_incoming") and (not row.get("id") or row["id"] not in seen):
            routes.append(row)
            seen.add(row.get("id"))
    for row in routes:
        # a returning transport lands at its origin, with whatever it brings back (a purchase on the market)
        dest, source = (row["origin"], row["target"]) if row["returning"] else (row["target"], row["origin"])
        if not dest["city_id"]:
            continue
        # the cell renders the routes as a JS literal inside an HTML attribute: a foreign city name never brings quotes or tags
        origin = re.sub(r"[\"'<>\&`]", "", source["name"])
        name = origin + (" (zarpou)" if row["sailed"] else " (carregando)" if row["tone"] == "load" else "")
        if row.get("loot_incoming"):
            name += " (saque)"
            origin = name
        for res in row["cargo"]:
            key = PANEL_RESOURCE.get(res["key"])
            if not key:
                continue
            out.setdefault(dest["city_id"], {}).setdefault(key, []).append(
                {"from_name": name, "amount": res["amount"], "arrival_ts": row["arrives_at"],
                 "origin": origin, "loading": row["loading"]})
    return out


def merge_routes(reading: list[dict], jobs: list[dict]) -> list[dict]:
    """One resource cell's routes: the reading's and the transport jobs'. The same transport (same origin) shows once:
    the reading's while sailing (the game's own arrival); the job's while the reading only saw it loading (the game
    then gives the end of the loading, not the arrival). Only text and numbers go out: the cell writes them as JS."""
    by_origin = {route["from_name"]: route for route in jobs}
    out = []
    for route in reading:
        job = by_origin.get(route["origin"])
        if job is not None and route["loading"]:
            continue                                   # the job knows the arrival
        by_origin.pop(route["origin"], None)
        out.append({"from_name": route["from_name"], "amount": route["amount"], "arrival_ts": route["arrival_ts"]})
    return out + list(by_origin.values())


def add_job_sends(moves: dict, sends: list[dict], city_names: dict[str, str], now=None) -> None:
    """The transport jobs know what they sent the moment they send it; a send the last reading has not seen yet (it
    left after the reading) joins the tab's Transportes, so the tab and the Cidades cells always agree."""
    moment = int((now or timezone.now()).timestamp())
    seen = {(row["origin"]["name"], row["target"]["city_id"]): row for row in moves.get("transports") or [] if not row["returning"]}
    added = []
    for send in sends:
        left = int(send["arrival_ts"]) - moment
        job = {"job_url": str(send.get("job_url") or ""), "job_label": str(send.get("job_label") or "Transportar")}
        row = seen.get((send["from_name"], str(send["to_city"])))
        if row is not None:
            if job["job_url"] and not row.get("job_url"):
                row.update(job)                     # the reading's row is this job's transport
            if row["sailed"] and left > 0:          # the reading saw it loading; the job knows when it lands
                row.update(arrives_at=int(send["arrival_ts"]), left=left, sailed=False, state="A caminho")
            continue
        if left <= 0:
            continue
        cargo = [{"key": k, "name": RESOURCES.get(k, (k, ""))[0], "image": RESOURCES.get(k, ("", "game/resources/icon_wood.png"))[1],
                  "amount": _int(v)} for k, v in sorted(send["cargo"].items(),
                  key=lambda kv: RESOURCE_ORDER.index(kv[0]) if kv[0] in RESOURCE_ORDER else 99) if _int(v) > 0]
        if not cargo:
            continue
        target_name = send["to_name"] or city_names.get(str(send["to_city"]), "?")
        added.append({
            "id": "", "kind": "transport", "label": "Transportar", "icon": "bi-box-seam", "state": "Enviado pelo job", "tone": "job",
            "returning": False, "sailed": False, "loading": False, "pirate": False,
            "origin": {"name": send["from_name"], "player": "", "city_id": str(send.get("from_city") or ""), "island_id": ""},
            "target": {"name": target_name, "player": "", "city_id": str(send["to_city"]), "island_id": ""},
            "arrives_at": int(send["arrival_ts"]), "left": left, "ships": [], "troops": [], "cargo": cargo,
            "cargo_total": sum(c["amount"] for c in cargo), "ship_count": 0, "troop_count": 0, **job,
        })
    if not added:
        return
    moves["transports"] = sorted((moves.get("transports") or []) + added, key=lambda row: row["arrives_at"] or 10**12)
    moves["count"] = moves.get("count", 0) + len(added)
    totals = {c["key"]: c["amount"] for c in moves.get("cargo") or []}
    for row in added:
        for res in row["cargo"]:
            totals[res["key"]] = totals.get(res["key"], 0) + res["amount"]
    moves["cargo"] = [{"key": k, "name": RESOURCES.get(k, (k, ""))[0], "image": RESOURCES.get(k, ("", ""))[1], "amount": v}
                      for k, v in sorted(totals.items(), key=lambda kv: RESOURCE_ORDER.index(kv[0]) if kv[0] in RESOURCE_ORDER else 99)]
    moves["cargo_total"] = sum(totals.values())



def decorate(moves: dict, own_cities: dict[str, tuple[str, int, int]], server_id: str = "") -> None:
    """What the rows show beside the route: each city's coordinates (one's own from the panel, the others from the
    latest dump of the world), the other player when a city is not one's own, and the cargo per merchant ship."""
    rows = [row for group in ("hostile", "transports", "military") for row in moves.get(group) or []]
    if not rows:
        return
    foreign_ids = {place["city_id"] for row in rows for place in (row["origin"], row["target"])
                   if place["city_id"] and place["city_id"] not in own_cities}
    coords = {city_id: (x, y) for city_id, (_name, x, y) in own_cities.items() if x or y}
    if foreign_ids and server_id:
        from apps.worldintel.models import WorldDumpCity
        from apps.worldintel.services.shared_map import in_use

        dump = in_use(server_id)
        if dump:
            for city_id, x, y in (WorldDumpCity.objects.filter(dump=dump, game_city_id__in=foreign_ids)
                                  .values_list("game_city_id", "island__x", "island__y")):
                coords[str(city_id)] = (x, y)
    for row in rows:
        for place in (row["origin"], row["target"]):
            xy = coords.get(place["city_id"])
            place["xy"] = f"{xy[0]}:{xy[1]}" if xy else ""
            place["own"] = place["city_id"] in own_cities
        other = row["target"] if not row["target"]["own"] else row["origin"] if not row["origin"]["own"] else None
        row["other_player"] = (other or {}).get("player", "") if other and other.get("city_id") else ""
        merchants = sum(ship["amount"] for ship in row["ships"] if ship["key"] in MERCHANT_SHIPS)
        row["per_ship"] = row["cargo_total"] // merchants if row["cargo_total"] and merchants else 0
    for group in ("hostile", "transports", "military"):
        moves[f"{group}_count"] = len(moves.get(group) or [])
