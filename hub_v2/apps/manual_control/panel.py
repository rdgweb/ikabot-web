"""N-474: what the panel drawn over the game shows, and the jobs it creates.

Everything comes from what the hub already stores: no reading here makes a request to the game. Only the account that is
open is told about -- other characters of the organization never appear, not even by name. The jobs created here wait for
the end of the control like any other job of the account.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from time import time
from urllib.parse import unquote

from django.core.cache import cache
from django.db.models import Q
from django.urls import get_urlconf, set_urlconf
from django.utils import timezone

from apps.orgs.scope import activate, deactivate

from .models import HeldJob, ManualControlSession

SCRIPT = Path(__file__).with_name("panel.js")
ROOF_SCRIPT = Path(__file__).with_name("roofs.js")
STYLE = Path(__file__).with_name("panel.css")
RESOURCES = ("wood", "wine", "marble", "crystal", "sulfur")
IMAGE = re.compile(r"^(?:units|buildings|resources)/[^/\\]+\.png$")
SETTING_KEY = "manual_control_panel"          # "0": only the tag with the end button, without a new version
WORLD_SECONDS = 300                   # thousands of cities, a few seconds to gather: shared by the whole organization
MAX_ORIGINS = 6                       # cities tried as the departure of a raid
ACCOUNT_SECONDS = 20
PREFS_SECONDS = 180 * 86400
SPY, SEND = 15, 2
SHIP_LOAD = 500                       # less than one ship is not worth a trip
KINDS = ("raid", "spy", "send")
# roofs, in the order the user's own characters get them: first the ones the game itself does not use
ROOFS = ("#7b3fa0", "#d98a1f", "#d1548f", "#1f8f8a", "#3f4650", "#59b4e6", "#7a4a25", "#efe8d6", "#a8174a", "#2f6fd0", "#5f9a2f", "#e6c02f")
MAX_ROOFS = 400
PLACES = ("bar", "panel", "spy", "win")
ACTIVE = ("queued", "scheduled", "running")
WAITS = "Na fila. Começa quando você encerrar o controle."


class Refused(Exception):
    """It cannot be done; the message is for the player."""


def enabled() -> bool:
    from apps.settings_app.utils import get_setting

    return get_setting(SETTING_KEY, "1") == "1"


@contextmanager
def _as_hub(session: ManualControlSession):
    """The gateway has no login and its own addresses: the data is narrowed to the account's organization, and the hub's
    services find the hub's addresses."""
    urlconf, token = get_urlconf(), activate(session.game_account.account.organization)
    set_urlconf("config.urls")
    try:
        yield session.game_account
    finally:
        set_urlconf(urlconf)
        deactivate(token)


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def _picture(path) -> str:
    """"units/hoplita.png" from a static address or path of the game's art."""
    path = unquote(str(path or "").split("?", 1)[0])
    return path.split("game/", 1)[1] if "game/" in path else ""


def _unit(name, count, icon="") -> list:
    from core.catalogs import UNIT_ICON_MAP

    return [_picture(icon or UNIT_ICON_MAP.get(str(name or ""))), _int(count), str(name or "")]


# -- the open account --------------------------------------------------------------

def account(session: ManualControlSession) -> dict:
    key = f"manual-panel-account:{session.pk}"
    found = cache.get(key)
    if found is None:
        with _as_hub(session) as ga:
            found = _account(ga, session)
        cache.set(key, found, ACCOUNT_SECONDS)
    return {**found, "roofs": roofs(session)}


def _account(ga, session) -> dict:
    from apps.accounts.avatars import initials
    from apps.game.views.dashboard import character_card

    card = character_card(ga)
    out = {"name": ga.name or ga.server_id, "initials": initials(ga.name), "avatar": bool(ga.avatar), "theme": _theme(ga, session.user),
           "cities": [], "totals": {}, "attacks": [], "moves": [], "warnings": [], "read": 0, **_jobs(ga, session)}
    if card is None:
        return out
    costs = _costs(ga)
    out["cities"] = [_city(city, costs) for city in card["cities"]]
    out["read"] = card["snapshot_epoch"] or 0
    out["totals"] = {**{k: [sum(c["res"][k]["have"] for c in out["cities"]), round(sum(c["res"][k]["rate"] for c in out["cities"]))]
                        for k in RESOURCES}, "gold": [_int(card["gold"]), _int(card["income"])]}
    out["ships"] = {"free": card["free_transporters"], "all": card["max_transporters"],
                    "big": card["free_freighters"], "bigs": card["max_freighters"]}
    moves = card["moves"]
    out["attacks"] = [{"city": row["target"]["name"], "at": row["arrives_at"], "pirate": row["pirate"]} for row in moves["hostile"]]
    if card["under_attack"] and not moves["attacks"]:
        out["attacks"].append({"city": "", "at": 0, "pirate": False})
    for row in sorted(moves["military"] + moves["transports"], key=lambda row: row["arrives_at"] or 9e9):
        back = row["returning"]
        out["moves"].append({"label": row["label"], "state": row["state"], "back": back, "at": row["arrives_at"],
                             "from": row["origin"]["name"], "to": row["target"]["name"], "raid": row["kind"] == "plunder",
                             "load": row["cargo_total"], "ships": row["ship_count"],
                             # where it lands and where it came from, with what it carries of each resource
                             "ends": [str(row[side]["city_id"]) for side in (("origin", "target") if back else ("target", "origin"))],
                             "cargo": {"crystal" if c["key"] == "glass" else c["key"]: c["amount"] for c in row["cargo"]}})
    for city in out["cities"]:
        if city["wine"] is not None and city["wine"] < 24:
            out["warnings"].append({"kind": "wine", "city": city["name"], "hours": city["wine"]})
        full = max(city["res"].values(), key=lambda r: r["have"] / r["cap"] if r["cap"] else 0)
        if full["cap"] and full["have"] >= .9 * full["cap"]:
            key = next(k for k, r in city["res"].items() if r is full)
            out["warnings"].append({"kind": "full", "city": city["name"], "res": key, "pct": min(100, round(100 * full["have"] / full["cap"]))})
    return out


def _pref(ga, user):
    from apps.game.models import DashboardCardPref

    return DashboardCardPref.objects.select_related("image").filter(user=user, game_account=ga).first() if user else None


def _theme_file(pref) -> Path | None:
    """The picture behind this account's card in the hub: the player's own or the theme's."""
    from django.contrib.staticfiles import finders

    from apps.game.services.card_prefs import THEMES, clean_settings, image_file

    look = clean_settings(pref.settings) if pref else {}
    if look.get("background") != "image":
        return None
    own = image_file(pref.image) if pref.image else None
    found = own or (finders.find(THEMES[look["theme"]]["image"]) if THEMES[look["theme"]]["image"] else None)
    return Path(found) if found else None


def _theme(ga, user) -> dict:
    """The colours the player gave to this account's card, for the panel to wear."""
    from apps.game.services.card_prefs import THEMES, clean_settings

    pref = _pref(ga, user)
    if pref is None:
        return {}
    look, picture = clean_settings(pref.settings), _theme_file(pref)
    back = {"gradient": [look["color1"], look["color2"]], "color": [look["color1"]] * 2}
    return {"accent": look["accent"] or THEMES[look["theme"]]["accent"], "night": look["theme"] == "black_gold", "back": back.get(look["background"], []),
            "image": hashlib.sha1(f"{picture}{picture.stat().st_mtime_ns}".encode()).hexdigest()[:10] if picture else ""}


def theme_image(session: ManualControlSession) -> tuple[str, bytes] | None:
    with _as_hub(session) as ga:
        found = _theme_file(_pref(ga, session.user))
    kinds = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
    return (kinds[found.suffix.lower()], found.read_bytes()) if found and found.suffix.lower() in kinds else None


def _jobs(ga, session) -> dict:
    from apps.jobs.models import Job
    from core.actions.registry import get_action_info

    seen, rows = set(), []
    for code, at in (Job.objects.filter(game_account=ga, status="scheduled", scheduled_for__gt=timezone.now())
                     .order_by("scheduled_for").values_list("action_code", "scheduled_for")[:40]):
        if code in seen:
            continue
        seen.add(code)
        info = get_action_info(code) or {}
        rows.append({"name": str(info.get("name") or info.get("label") or f"Ação {code}"), "at": int(at.timestamp())})
        if len(rows) == 4:
            break
    return {"jobs": rows, "held": HeldJob._base_manager.filter(session=session).count()
            + Job.objects.filter(game_account=ga, status="queued", manual_hold__isnull=True).count()}


def _costs(ga):
    """(building, level, city) -> cost and seconds of the next level, with the account's discounts."""
    from apps.jobs.services import construction_preview as cp
    from apps.jobs.services.building_tables import load_building_tables
    from apps.jobs.views.create import _resolve_construction_modifiers

    tables = load_building_tables(cp.BUILDING_TO_IKA_TOOLS.values()) or {}
    research, time_cut, government = _resolve_construction_modifiers(1002, ga)

    def of(city):
        reducers, chronos = cp._city_reducer_levels(city)
        faster = cp._get_chronos_reduction(tables.get("chronos_forge") or [], chronos)

        def cost(building, level) -> tuple[dict, int]:
            rows = tables.get(cp.BUILDING_TO_IKA_TOOLS.get(cp._canonical_building_id(building)) or "") or []
            row = next((r for r in rows if _int(r.get("level")) == level + 1), None)
            if row is None:
                return {}, 0
            need = {("crystal" if k == "glas" else k): cp._cost_after_reduction(_int(row.get(k)), research, reducers.get(k, 0))
                    for k in cp.RESOURCE_KEYS}
            return ({k: v for k, v in need.items() if v},
                    cp._adjusted_time(cp._seconds_from_duration(str(row.get("building_time") or "")), time_cut, faster, government))
        return cost
    return of


def _building(info) -> str:
    return f"buildings/{info['icon']}" if info.get("icon") else ""


def _named(name) -> str:
    """The picture of a building known by its name."""
    from core.catalogs import BUILDING_CATALOG

    return next((_building(info) for info in BUILDING_CATALOG.values() if info.get("name") == name), "")


def _city(city: dict, costs) -> dict:
    from apps.espionage.services.travel import archive_level
    from core.catalogs import get_building_info

    cost_of, buildings, work, levels = costs(city), {}, None, {}
    for item in city.get("buildings") or []:
        if not isinstance(item, dict) or item.get("building") in (None, "", "empty"):
            continue
        info, level = get_building_info(item["building"]), _int(item.get("level"))
        need, seconds = cost_of(item["building"], level + bool(item.get("is_upgrading")))
        picture = _building(info)
        buildings[str(item.get("position"))] = [info["name"], picture, level, need, seconds]
        levels.setdefault(picture, []).append(level)
        if item.get("is_upgrading"):
            work = {"name": info["name"], "img": picture, "from": level, "to": level + 1, "end": _int(item.get("construction_end_at"))}
    if work is None:
        parts = (city.get("construction_plan") or {}).get("parts") or []
        if parts:
            name, first, _last = parts[0]
            seconds = next((b[4] for b in buildings.values() if b[0] == name and b[2] == first - 1), 0)
            work = {"name": name, "img": _named(name), "from": first - 1, "to": first, "seconds": seconds}
    res = {}
    for row in city.get("resource_projections") or []:
        held = _int(row.get("construction_reserved_local")) + _int(row.get("workshop_reserved_local"))
        routes = row.get("in_transit_routes") or []
        own_way = _int(row.get("construction_en_route")) + _int(row.get("workshop_en_route"))
        missing = _int(row.get("construction_reserved_shortfall")) + _int(row.get("workshop_reserved_shortfall"))
        res[row["key"]] = {"have": _int(row.get("current")), "need": held + own_way + missing, "way": own_way,
                           "come": _int(row.get("in_transit_total")), "at": min((r["arrival_ts"] for r in routes if r.get("arrival_ts")), default=0),
                           "rate": row.get("net_hour") or 0, "cap": _int(row.get("capacity"))}
    for key in RESOURCES:
        res.setdefault(key, {"have": _int(city.get(key)), "need": 0, "way": 0, "come": 0, "at": 0, "rate": 0, "cap": 0})
    return {"id": str(city.get("id")), "name": str(city.get("name") or ""), "x": _int(city.get("x")), "y": _int(city.get("y")),
            "archive": archive_level(city), "res": res, "work": work, "wine": city.get("wine_hours"), "buildings": buildings,
            "levels": {k: sorted(v, reverse=True) for k, v in levels.items()},
            "troops": [_unit(u["name"], u["count"]) for u in city.get("troops") or []],
            "fleet": [_unit(u["name"], u["count"]) for u in city.get("fleet") or []]}


# -- the world around --------------------------------------------------------------

def world(session: ManualControlSession) -> dict:
    """Spied cities, as rows, and the friends' cities of this world."""
    key = _world_key(session.game_account)
    kept = cache.get(key)
    if kept and (kept["at"] > time() - WORLD_SECONDS or not cache.add(f"{key}:busy", 1, 60)):
        return kept["world"]                                          # somebody else is already gathering it again
    with _as_hub(session) as ga:
        units: dict = {}
        rows = []
        for t in _targets(ga.account.organization, ga.server_id):
            row = _target(t)
            row["units"] = [[units.setdefault((picture, name), len(units)), count] for picture, count, name in row["units"]]
            rows.append([row[k] for k in TARGET_ROW])
        found = {"targets": rows, "units": list(units), "friends": _friends(ga.account.organization, ga.server_id),
                 "islands": _islands(ga.account.organization, ga.server_id)}
    cache.set(key, {"at": time(), "world": found}, 6 * WORLD_SECONDS)
    cache.delete(f"{key}:busy")
    return found


TARGET_ROW = ("id", "x", "y", "name", "owner", "ally", "res", "total", "units", "seen", "wall", "read", "old", "state", "done")


def _world_key(ga) -> str:
    return f"manual-panel-world:{ga.account.organization_id}:{ga.server_id}"


def _targets(organization, server_id, city_ids=None) -> list:
    from apps.worldintel.services.targets import raid_targets

    return raid_targets(organization, server_id, min_total=0, city_ids=city_ids, tabs=True)["targets"]


def _target(t: dict) -> dict:
    x, _, y = (t["coords"] or "0:0").partition(":")
    state = ("vacation" if t["vacation"] else "skip" if t["multi"] or t["ignored"] else "queue" if t["queue_position"]
             else "raid" if t["state"] == "raiding" else "done" if t["state"] == "raided" else "")
    return {"id": str(t["city_id"]), "x": _int(x), "y": _int(y), "name": t["name"], "owner": t["owner"], "ally": t["ally"],
            "res": [r["amount"] for r in t["resources"]], "total": t["total"],
            "units": [_unit(u["name"], u["count"], u["icon"]) for u in t["units"]],
            "seen": int(t["garrison_at"].timestamp()) if t["garrison_at"] else 0, "wall": t["wall"],
            "read": int(t["read_at"].timestamp()), "old": t["expired"], "state": state,
            "done": int(t["raided_at"].timestamp()) if t["raided_at"] else 0}


def _islands(organization, server_id) -> list:
    """[x, y, level of the forest, luxury good, its level, level of the monument] of every island in the newest whole map."""
    from apps.worldintel.models import WorldDumpIsland
    from apps.worldintel.services.shared_map import newest

    dump = newest(organization, server_id)
    return [list(row) for row in WorldDumpIsland._base_manager.filter(dump=dump).order_by().values_list(
        "x", "y", "wood_level", "resource_type", "resource_level", "miracle_level")] if dump else []


def _friends(organization, server_id) -> list:
    """[city id, x, y, player] of who is never to be raided; the organization's own characters are left out."""
    from apps.accounts.models import GameAccount
    from apps.worldintel.models import WorldDumpCity
    from apps.worldintel.services.marks import _norm, friends, is_marked
    from apps.worldintel.services.shared_map import newest

    mates, dump = friends(organization, server_id), newest(organization, server_id)
    if dump is None or not (mates[0] or mates[1]):
        return []
    own = {_norm(n) for n in GameAccount._base_manager.filter(account__organization=organization, server_id=server_id).values_list("name", flat=True)}
    rows = (WorldDumpCity.objects.filter(Q(owner_id__in=mates[0]) | Q(owner_name__in=mates[1]), dump=dump).order_by()
            .values_list("game_city_id", "island__x", "island__y", "owner_id", "owner_name"))
    return [[str(city), x, y, name] for city, x, y, owner, name in rows if _norm(name) not in own and is_marked(owner, name, mates)]


# -- jobs ---------------------------------------------------------------------------

def _may(session) -> None:
    from apps.access_control.policy import allowed

    user = session.user
    if user is None or not user.is_active or not (user.is_superuser or allowed(user, "organization.jobs.manage", session.game_account.account.organization)):
        raise Refused("Seu acesso não cria jobs nesta organização.")


def plan(session: ManualControlSession, kind: str, city: str) -> dict:
    """What the job would do, for the player to confirm."""
    _may(session)
    with _as_hub(session) as ga:
        return {"raid": _raid_plan, "spy": _spy_plan, "send": _send_plan}[kind](ga, city)["says"]


def create(session: ManualControlSession, kind: str, city: str, stamp: str) -> str:
    """Creates it, only if it still is what the player saw (`stamp`)."""
    from apps.audit.services import record

    _may(session)
    if not cache.add(f"manual-panel-do:{session.pk}:{kind}:{city}", 1, 10):
        raise Refused("Já pedido. Aguarde alguns segundos.")
    with _as_hub(session) as ga:
        found = {"raid": _raid_plan, "spy": _spy_plan, "send": _send_plan}[kind](ga, city)
        if found["says"]["stamp"] != stamp:
            raise Refused("Os dados mudaram. Confira de novo.")
        found["go"]()
        record("control.job", target=ga, target_label=f"{ga.name or '-'} ({ga.server_id})", user=session.user, details={"kind": kind, "city": city})
        from apps.worldintel.views import targets_changed
        targets_changed(ga.account.organization)
    cache.delete_many([f"manual-panel-account:{session.pk}", _world_key(session.game_account)])
    return WAITS


def _raid_plan(ga, city: str) -> dict:
    from apps.worldintel.services.raid_queue import queue_errors, start_queues
    from apps.worldintel.services.raid_review import RaidReview

    organization = ga.account.organization
    target = next(iter(_targets(organization, ga.server_id, [city])), None)
    if target is None:
        raise Refused("Sem espionagem do armazém desta cidade.")
    state = _target(target)["state"]
    if state in ("vacation", "skip", "queue", "raid"):
        raise Refused({"vacation": "O jogador está de férias.", "skip": "Alvo marcado para não roubar."}.get(state, "Já tem saque nesta cidade."))
    mine = next((a for a in target["accounts"] if a["ga_id"] == str(ga.pk)), None)
    if mine is None:
        raise Refused("Nenhuma cidade desta conta pode atacar.")
    first = None
    for source in mine["cities"][:MAX_ORIGINS]:                       # the nearest city whose troops are enough
        review = RaidReview({str(ga.pk)}, sequential=True)
        review.add(target, mine, source["city_id"])
        row = review.rows[0]
        first = first or (review, source)
        if not row["missing"] and not row.get("waiting_units"):
            break
    else:
        review, source = first
        row = review.rows[0]
    wrong = row["missing"] or queue_errors(review.rows, organization)
    if wrong:
        raise Refused(str(wrong[0]))

    def go():
        created, failed = start_queues(review.rows, organization)
        if not created:
            raise Refused(str(failed[0]) if failed else "O saque não foi criado.")

    place = row.get("position") or 1
    return {"go": go, "says": {
        "stamp": f"{source['city_id']}-{target['read_at'].timestamp():.0f}-{target['total']}", "from": source["city"], "trip": source["trip"],
        "text": row["estimate"], "place": place if place > 1 else 0, "old": bool(target["expired"]),
        "units": [_unit(u["name"], u["qty"], u.get("icon")) for u in row.get("units") or []]}}


def _spy_plan(ga, city: str) -> dict:
    from apps.espionage.services import travel
    from apps.jobs.models import Job
    from apps.jobs.services.workflows import create_job_with_workflow
    from apps.worldintel.models import WorldDumpCity
    from apps.worldintel.services.marks import friend_target, friends, is_marked
    from apps.worldintel.services.shared_map import newest

    dump = newest(ga.account.organization, ga.server_id)
    seen = WorldDumpCity.objects.select_related("island").filter(dump=dump, game_city_id=city).first() if dump else None
    spied = None if seen else next(iter(_targets(ga.account.organization, ga.server_id, [city])), None)
    if seen:
        target = (seen.name, seen.owner_name, str(seen.owner_id or ""), str(seen.island.island_id), (seen.island.x, seen.island.y))
    elif spied:                                                       # newer than the map
        target = (spied["name"], spied["owner"], str(spied["owner_id"] or ""), str(spied["island_id"]), tuple(map(_int, spied["coords"].split(":"))))
    else:
        raise Refused("Esta cidade ainda não está no mapa do hub.")
    name, owner, owner_id, island_id, spot = target
    if friend_target(ga, city_id=city) or is_marked(owner_id, owner, friends(ga.account.organization, ga.server_id)):
        raise Refused(f"{owner} é seu amigo.")
    for raw in Job.objects.filter(game_account=ga, action_code=SPY, status__in=ACTIVE).values_list("inputs_json", flat=True):
        if str(_inputs(raw).get("target_city_id") or "") == city:
            raise Refused("Já tem espionagem nesta cidade.")
    homes = sorted((travel.island_distance((_int(c.get("x")), _int(c.get("y"))), spot), str(c["id"]), str(c.get("name") or ""))
                   for c in _cities(ga) if any((b or {}).get("building") == "safehouse" for b in c.get("buildings") or []))
    if not homes:
        raise Refused("Nenhuma cidade desta conta tem Esconderijo.")
    source = homes[0]
    inputs = {"city_id": source[1], "target_city_id": city, "island_id": island_id, "target_city_name": name,
              "target_owner": owner, "target_owner_id": owner_id, "mission_id": "5,6",
              "max_detection_risk": 35, "recall_after": True, "save_reports": True, "delete_after_save": False}
    return {"go": lambda: create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node, action_code=SPY,
                                                   inputs=inputs, status="queued", trigger_type="manual"),
            "says": {"stamp": f"{source[1]}-{city}", "from": source[2], "trip": 0, "text": "Armazém e tropas", "units": []}}


def _inputs(raw) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _cities(ga) -> list:
    from apps.jobs.services.construction_preview import _snapshot_cities

    return _snapshot_cities(ga)


def _send_plan(ga, city: str) -> dict:
    """What the city still lacks for its work, taken from what the other cities have to spare: as few trips as possible."""
    from apps.game.views.dashboard import character_card
    from apps.jobs.models import Job
    from apps.jobs.services.construction_preview import WINE_GUARD_HOURS, _origin_reserve
    from apps.jobs.services.workflows import create_job_with_workflow

    card = character_card(ga)
    cities = {str(c["id"]): c for c in (card or {}).get("cities") or []}
    if city not in cities:
        raise Refused("Cidade não encontrada.")

    def rows(c):
        return {r["key"]: r for r in c.get("resource_projections") or []}

    missing = {k: _int(r.get("construction_reserved_shortfall")) + _int(r.get("workshop_reserved_shortfall")) for k, r in rows(cities[city]).items()}
    asked = [_inputs(raw) for raw in Job.objects.filter(game_account=ga, action_code=SEND, status__in=ACTIVE).values_list("inputs_json", flat=True)]
    for job in asked:                                                 # asked for and not at sea yet: the reading does not know
        if str(job.get("to_city") or "") == city and not job.get("sent_resources"):
            for k in missing:
                missing[k] -= _int(job.get(k))
    missing = {k: v for k, v in missing.items() if v > 0}
    if not missing:
        raise Refused("Não falta nada, ou já está na fila.")
    keep = _origin_reserve(ga)[0]
    spare = {}
    for cid, c in cities.items():
        if cid == city:
            continue
        left = {}
        for k, r in rows(c).items():
            guard = max(0, _int(c.get("wine_consumption"))) * WINE_GUARD_HOURS if k == "wine" else 0
            out = sum(_int(job.get(k)) for job in asked if str(job.get("from_city") or "") == cid and not job.get("sent_resources"))
            left[k] = max(0, _int(r.get("current")) - _int(r.get("construction_reserved_local")) - _int(r.get("workshop_reserved_local")) - keep - guard - out)
        spare[cid] = left
    sends = []
    while missing and spare:
        cid = max(spare, key=lambda c: sum(min(v, spare[c].get(k, 0)) for k, v in missing.items()))
        takes = {k: min(v, spare[cid].get(k, 0)) for k, v in missing.items() if spare[cid].get(k, 0) > 0}
        if not takes:
            break
        left = {k: v - takes.get(k, 0) for k, v in missing.items() if v > takes.get(k, 0)}
        if left and sum(takes.values()) < SHIP_LOAD:
            break
        sends.append((cid, takes))
        missing = left
        del spare[cid]
    if not sends:
        raise Refused("Nenhuma outra cidade tem sobra para mandar.")

    def go():
        for cid, takes in sends:
            create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node, action_code=SEND, status="queued", trigger_type="manual",
                                     inputs={"from_city": cid, "from_city_name": str(cities[cid].get("name") or ""), "to_city": city,
                                             "to_city_name": str(cities[city].get("name") or ""), "confirm_arrival": True, **takes})

    return {"go": go, "says": {
        "stamp": "-".join(f"{cid}:{k}{v}" for cid, takes in sends for k, v in takes.items()), "from": "", "trip": 0, "text": "", "units": [],
        "sends": [{"from": str(cities[cid].get("name") or ""), "res": takes} for cid, takes in sends], "missing": missing}}


# -- the colour of the roofs (N-479): only in the screen of who chose it -----------------

def _player(name) -> str:
    return str(name or "").strip().lower()[:60]


def _own(ga) -> list:
    from apps.accounts.models import GameAccount

    names = (GameAccount._base_manager.filter(account__organization_id=ga.account.organization_id, server_id=ga.server_id)
             .order_by("created_at", "pk").values_list("name", flat=True))
    return list(dict.fromkeys(filter(None, map(_player, names))))


def roofs(session: ManualControlSession) -> dict:
    """{player: colour}: one for each of the user's own characters, over it what the user chose for anybody."""
    from .models import RoofColors

    ga = session.game_account
    chosen = RoofColors.objects.filter(user_id=session.user_id, server_id=ga.server_id).values_list("colors", flat=True).first() or {}
    return {**{name: ROOFS[i % len(ROOFS)] for i, name in enumerate(_own(ga))}, **chosen}


def save_roof(session: ManualControlSession, player: str, color: str) -> None:
    from django.db import transaction

    from .models import RoofColors

    player, ga = _player(player), session.game_account
    if session.user_id is None or not player or (color and color not in ROOFS):
        raise Refused("Não deu para guardar a cor.")
    with transaction.atomic():
        row, _ = RoofColors.objects.select_for_update().get_or_create(user_id=session.user_id, server_id=ga.server_id)
        if color or player in _own(ga):
            row.colors[player] = color
        else:
            row.colors.pop(player, None)
        if len(row.colors) > MAX_ROOFS:
            raise Refused("Muitos jogadores pintados. Tire a cor de algum.")
        row.save(update_fields=["colors", "updated_at"])


# -- how the player left it ---------------------------------------------------------

def _prefs_key(session) -> str:
    return f"manual-panel-prefs:{session.user_id}"


def prefs(session: ManualControlSession) -> dict:
    return cache.get(_prefs_key(session)) or {}


def save_prefs(session: ManualControlSession, raw: str) -> None:
    """Folded, closed, tab, closed sections and where each piece was dragged to: every session has an address of its own, so the browser cannot keep it."""
    if session.user_id is None or len(raw) > 1000:
        return
    sent = _inputs(raw)
    shut = sent.get("shut") if isinstance(sent.get("shut"), dict) else {}
    place = sent.get("place") if isinstance(sent.get("place"), dict) else {}
    cache.set(_prefs_key(session), {**{k: 1 if sent.get(k) else 0 for k in ("fold", "open", "tab", "plain", "nolv", "noroof")},
                                    "op": max(40, min(100, _int(sent.get("op")) or 100)),
                                    "shut": {k: 1 for k in list(shut)[:20] if re.fullmatch(r"[a-z]{1,12}", str(k))},
                                    "place": {k: [_int(v[0]), _int(v[1])] for k, v in place.items()
                                              if k in PLACES and isinstance(v, list) and len(v) == 2}}, PREFS_SECONDS)


# -- files ----------------------------------------------------------------------------

@lru_cache(maxsize=1)
def script() -> bytes:
    style = json.dumps(STYLE.read_text(encoding="utf-8"))
    return f"window.__ikabotControl&&(window.__ikabotControl.css={style});\n{ROOF_SCRIPT.read_text(encoding='utf-8')}\n{SCRIPT.read_text(encoding='utf-8')}".encode()


@lru_cache(maxsize=1)
def version() -> str:
    return hashlib.sha1(script()).hexdigest()[:10]


def image(path: str) -> bytes | None:
    from django.contrib.staticfiles import finders

    found = finders.find(f"game/{path}") if IMAGE.match(path) else None
    return Path(found).read_bytes() if found else None


def avatar(session: ManualControlSession) -> tuple[str, bytes] | None:
    from django.contrib.staticfiles import finders

    from apps.accounts.avatars import avatar_bytes

    value = str(session.game_account.avatar or "")
    sent = avatar_bytes(value)
    if sent or not value or value.startswith("data:"):
        return sent
    found = finders.find(value)
    return ("image/png" if value.endswith(".png") else "image/jpeg", Path(found).read_bytes()) if found else None
