"""N-469: the players marked as piracy targets: which accounts go for each one, and why it is not being raided now."""
from __future__ import annotations

import math
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import hunt
from .models import PiracyColony, PiracyRaid


def _day(when) -> str:
    return f"{timezone.localtime(when):%d/%m}"


def _hour(when) -> str:
    return f"{timezone.localtime(when):%d/%m %H:%M}"


def _points(value: int) -> str:
    return f"{value:,}".replace(",", ".")


LOOK_FOR_ROOM = hunt.MARKED_TOP   # islands around the player where a place for a colony is looked for


def _room(field, row, top: int) -> dict:
    """The nearest place for a colony to a town of the player, and the fortress level that reaches it from there."""
    near = next(iter(hunt.rooms(field, field.spot(row), LOOK_FOR_ROOM)), None)
    if near is None:
        return {"ok": False, "top": top, "level": None, "gap": 99}
    level, gap, island = near
    return {"ok": level <= top, "top": top, "level": level, "gap": round(gap, 1), "x": island["x"], "y": island["y"]}


def _where(field, avatar_id: str, row, top: int) -> tuple:
    """(the town to go for, its room): of those with a fortress in the list of the day or on the map, the one that asks for
    the lowest level; one that looks made to raid and leave only when there is no other."""
    listed = row is not None and row.list_at == field.list_at
    towns = [row] if row is not None and field.spot(row) and (listed or not field.places.get(avatar_id)) else []
    towns += [field.stand_in(avatar_id, t, row if listed else None) for t in field.places.get(avatar_id) or []
              if not (towns and t["game_city_id"] == row.city_id)]
    if field.dump is None or not towns:
        return None, None
    ways = [(field.mobile(t), _room(field, t, top), t) for t in towns]
    mobile, room, town = min(ways, key=lambda w: (w[0], w[1]["level"] or 99, w[1]["gap"], w[2].city_id))
    return town, {**room, "mobile": mobile}


def _climb(colony, room: dict | None, hours) -> dict | None:
    """What goes up above the level that the settlers pay for: a colony already there, or the one that would be founded."""
    if colony is not None and colony.status == PiracyColony.BUILDING and colony.wanted_level > max(hunt.COLONY_GOODS):
        arrives = parse_datetime(str((colony.supply or {}).get("arrives") or ""))
        coming = bool(arrives and arrives > timezone.now())
        note = f"recursos a caminho, chegam {_hour(arrives)}" if coming else colony.message[:1].upper() + colony.message[1:] if colony.message else (
            f"obra até {_hour(colony.next_at)}" if colony.next_at else "")
        return {"title": f"Nível {colony.level} de {colony.wanted_level}", "note": note, "steps": _steps(colony.wanted_level, colony.level),
                "wood": colony.supply.get("wood") if coming else 0, "marble": colony.supply.get("marble") if coming else 0}
    if colony is not None or not room or not room["ok"] or room["level"] <= max(hunt.COLONY_GOODS) or room["mobile"]:
        return None
    first, more = hunt.COLONY_GOODS[max(hunt.COLONY_GOODS)], hunt.climb_goods(0, room["level"])
    return {"title": f"Sobe até o nível {room['level']}", "room": True, "steps": _steps(room["level"]), "about": True,
            "wood": round(first["wood"] + more["wood"], -2), "marble": round(first["marble"] + more["marble"], -2),
            "seconds": round(hours * 3600 + hunt.climb_time(room["level"], hours).total_seconds()) if hours is not None else 0}


def _steps(wanted: int, level: int | None = None) -> list[dict]:
    return [{"n": n, "state": "" if level is None else "ok" if n <= level else "now" if n == level + 1 else ""} for n in range(1, wanted + 1)]


def _accounts(field, now) -> list[dict]:
    """The accounts of the world with a fortress job, with what each one can do now."""
    from .services import town_room

    out = []
    for ga, inputs in hunt.jobs_of(field.organization, field.server_id).values():
        chosen, crew = hunt.options(inputs), hunt._number(inputs.get("last_complete_crew_points"))
        towns = hunt._towns(ga)
        final = bool(inputs.get("piracy_final_phase_active"))
        colonies = list(PiracyColony._base_manager.filter(game_account=ga, status__in=PiracyColony.OPEN))
        mine = list(PiracyColony._base_manager.filter(game_account=ga, status__in=(PiracyColony.DONE, PiracyColony.FAILED)))
        gone = {c.town_id for c in mine if c.status == PiracyColony.DONE and c.town_id}
        here = [t for t in towns if str(t.get("id")) not in gone]
        known = {str(t.get("id")) for t in here}
        room = town_room(here)
        out.append({
            "ga": ga, "chosen": chosen, "crew": crew,
            # the points above the bonus can still become crew before the raid, out of the final phase
            "can": 0 if final else max(0, hunt._number(inputs.get("last_capture_points")) - hunt.BONUS_POINTS) // hunt.FACTOR,
            "room": None if room is None else room - sum(1 for c in colonies if not c.town_id or c.town_id not in known),
            "slots": chosen["hunt_colonies"] >= hunt.ALL_SLOTS or len(colonies) < chosen["hunt_colonies"],
            "home": next((t for t in towns if str(t.get("id")) == str(inputs.get("city_id")) and t.get("x") and t.get("y")), None),
            "level": hunt._number(inputs.get("last_fortress_level")),
            "ready": [c for c in colonies if c.status == PiracyColony.READY],
            "failed": [c for c in mine if c.status == PiracyColony.FAILED and c.closed_at and c.closed_at > now - hunt.FOUND_AGAIN],
            "leave": hunt.sources(towns, hunt.temporary_towns(ga.pk), chosen["hunt_fortress_level"]) if towns else [],
        })
    return out


# (key, label, unit, step of the buttons, icon)
RULES = (("hunt_min_points", "A partir de", "pontos", 1000, "bi-trophy"), ("hunt_crew", "Tripulação de", "ou mais", 100, "bi-people-fill"),
         ("hunt_travel_hours", "Viagem até", "horas", 1, "bi-water"), ("every_days", "Um roubo a cada", "dias", 1, "bi-calendar-week"),
         ("hunt_tries", "Para após", "sem resultado", 1, "bi-x-octagon"), ("hunt_rest_days", "E descansa", "dias", 1, "bi-moon"),
         ("hunt_fortress_level", "Fortaleza até", "nível", 1, "bi-arrow-up-circle"))
SAID = {"every_days": "toda lista", "hunt_fortress_level": "padrão"}      # what is not of the account when left blank


def _rules(own: dict, accounts: list[dict]) -> list[dict]:
    """The rules for the form: the value of its own, or what the accounts do (when all do the same)."""
    out = []
    for key, label, unit, by, icon in RULES:
        usual = {a["chosen"].get(key) for a in accounts}
        low, high = hunt.OWN_RULES[key]
        out.append({"key": key, "label": label, "unit": unit, "by": by, "icon": icon, "low": low, "high": high, "value": own.get(key),
                    "std": SAID.get(key, "da conta"),
                    "usual": hunt.MARKED_LEVEL if key == "hunt_fortress_level" else None if key == "every_days" or len(usual) != 1 else usual.pop()})
    return out


def _trip(account: dict, spot) -> tuple[bool, float | None]:
    """(whether it raids from where it already is, hours until the settlers get there)."""
    bases = [(c.level, (c.x, c.y)) for c in account["ready"]]
    if account["chosen"]["hunt_direct"] and account["home"]:
        bases.append((account["level"], (hunt._number(account["home"]["x"]), hunt._number(account["home"]["y"]))))
    if any(math.dist(spot, at) <= level for level, at in bases):
        return True, 0
    return False, hunt.nearest(spot, account["leave"]) * hunt.SHIP_MINUTES / 60 if account["leave"] else None


def row_unseen(row) -> bool:
    return getattr(row, "unseen", False)


def _problem(field, account: dict, row, near: bool, hours, room: dict) -> str:
    """Why this account does not go for the player now; "" when it may."""
    ga, chosen = account["ga"], field.ruled(row.avatar_id, account["chosen"])
    if not chosen["hunt_enabled"]:
        return "ciclo especial desligado"
    if field.spared(row, ga.pk):
        return "mesma aliança"
    if not row_unseen(row) and row.score < chosen["hunt_min_points"]:
        return f"só vai com {_points(chosen['hunt_min_points'])} pontos"
    until = field.failures(row.avatar_id, ga.pk, chosen)[1]
    if until:
        return f"de fora até {_hour(until)}"
    crew = account["crew"]
    soon = hunt.crew_soon(crew, account["can"], account["chosen"])
    if soon < chosen["hunt_crew"]:
        return f"faltam {_points(chosen['hunt_crew'] - soon)} de tripulação"
    field.crew = crew
    if not field.worth(row.avatar_id, ga.pk, chosen):
        return f"pede mais de {_points(max(field.need(row.avatar_id, ga.pk), field.crew_of(row.avatar_id)))} de tripulação"
    if near:
        return ""
    if room["mobile"]:
        return "só a cidade móvel tem fortaleza"
    if not room["ok"]:
        return f"sem vaga ao alcance da colônia nível {room['top']}"
    if hours is None:
        return "cidades ainda não lidas"
    if hours > chosen["hunt_travel_hours"]:
        return f"longe, o limite é {chosen['hunt_travel_hours']}h"
    if field.now + timedelta(hours=hours) + hunt.climb_time(room["level"], hours) + hunt.ONE_MORE_RAID > field.ends:
        return "não chega antes do fim da rodada"
    if not account["slots"] or (account["room"] or 0) <= 0:
        return "sem vaga para colônia"
    again = [c.closed_at + hunt.FOUND_AGAIN for c in account["failed"] if c.arrives_at or c.avatar_id == row.avatar_id]
    return f"funda de novo a partir de {_hour(max(again))}" if again else ""


def _state(field, row, seen: list, names: dict, colony) -> tuple[str, str]:
    """(tone, what keeps everybody from it or is already going on); ("", "") when it depends on the account. row: the line
    of the list, or the one that stands for a town seen on the map."""
    if field.list_at is None:
        return "wait", "Esperando a primeira lista da rodada"
    if row is None:
        return "off", "Ainda não apareceu no ranking desta rodada"
    mine = {"game_account__account__organization": field.organization, "game_account__server_id": field.server_id, "avatar_id": row.avatar_id}
    raid = PiracyRaid._base_manager.filter(**mine, status=PiracyRaid.SENT).order_by("-sent_at").first()
    if raid:
        return "go", f"{names.get(raid.game_account_id, 'Uma conta')} saiu para roubar" + (f", chega {_hour(raid.lands_at)}" if raid.lands_at and raid.lands_at > field.now else "")
    if colony:
        who = names.get(colony.game_account_id, "uma conta")
        return "go", {
            PiracyColony.SAILING: f"Colônia de {who} a caminho" + (f", chega {_hour(colony.arrives_at)}" if colony.arrives_at else ""),
            PiracyColony.BUILDING: f"Colônia de {who} subindo a fortaleza",
            PiracyColony.LEAVING: f"Colônia de {who} sendo abandonada",
        }.get(colony.status, f"Colônia de {who} pronta para o roubo")
    if row.list_at != field.list_at:
        return "off", f"Fora de vista desde {_day(row.list_at)}"
    if field.trend(row) == "fell":
        return "off", f"Caiu de {_points(seen[-2].score)} para {_points(row.score)}: converteu ou foi roubado"
    if (field.towns.get(row.city_id) or {}).get("state") == "vacation":
        return "off", "Em férias"
    if not (row.city_id and row.island_id and field.spot(row)):
        return "off", "Cidade ainda não encontrada no mapa"
    if row.avatar_id in field.raided and field.raided[row.avatar_id] >= row.list_at:
        return "wait", "Já roubado nesta lista, espera a próxima"
    if field.rested(row.avatar_id):
        return "wait", f"Descansa até {_hour(field.rested(row.avatar_id))}"
    return "", ""


def cards(organization, server_id: str, now=None, only=None) -> list[dict]:
    """One for each marked player. `only`: just that mark."""
    from apps.accounts.avatars import avatar_url, initials
    from apps.accounts.models import GameAccount
    from apps.worldintel.services.changes import map_url
    from apps.worldintel.services.marks import friends, is_marked, mark_accounts, marks_of

    marks = list(marks_of(organization, server_id, "pirate_target").order_by("owner_name"))
    mates = friends(organization, server_id) if marks else (set(), set())
    marks = [m for m in marks if (only is None or m.pk == only) and not is_marked(m.owner_id, m.owner_name, mates)]
    if not marks:
        return []
    field = hunt.Field(organization, server_id, now, looking=True)
    if field.dump is None:                                           # no list of the round yet
        newest = hunt._newest_map(organization, server_id)
        if newest is not None:
            field.look_at_map(newest)
    accounts, picks = _accounts(field, field.now), mark_accounts(marks)
    everyone = {ga.pk: ga for ga in GameAccount._base_manager.filter(account__organization=organization, server_id=server_id)}
    names = {pk: ga.name for pk, ga in everyone.items()}
    able = [a for a in accounts if a["chosen"]["hunt_enabled"]]
    out = []
    for mark in marks:
        seen = next((rows for avatar, rows in field.players.items()
                     if is_marked(avatar, rows[-1].player_name, ({mark.owner_id} if mark.owner_id else set(), {mark.owner_name.strip().casefold()}))), [])
        row, chosen = (seen[-1] if seen else None), picks.get(mark.pk) or set()
        own = hunt.own_rules(mark.rules)
        avatar = row.avatar_id if row else mark.owner_id or next((k for k, name in field.named.items() if name.casefold() == mark.owner_name.casefold()), "")
        goal, room = _where(field, avatar, row, own.get("hunt_fortress_level", hunt.MARKED_LEVEL))
        unseen = goal is not None and row_unseen(goal)
        spot = field.spot(goal) if goal is not None else None
        colony = PiracyColony._base_manager.filter(game_account__account__organization=organization, game_account__server_id=server_id, avatar_id=avatar,
                                                   status__in=PiracyColony.OPEN).order_by("-created_at").first() if avatar else None
        listed = bool(row) and row.list_at == field.list_at
        tone, why = _state(field, row if listed else goal if unseen else row, seen, names, colony)
        town = (field.towns.get(goal.city_id) or {}) if goal is not None else {}
        if room and room.get("x") is not None:
            room["map"] = map_url(f"{room['x']}:{room['y']}", server_id)
        shown = able + [a for a in accounts if a not in able and a["ga"].pk in chosen]
        tiles = []
        for account in shown:
            near, hours = _trip(account, spot) if spot else (False, None)
            tiles.append({"ga": account["ga"], "on": account["ga"].pk in chosen, "crew": account["crew"], "near": near,
                          "seconds": round(hours * 3600) if hours else 0, "far": hours if hours is not None else 999,
                          "problem": _problem(field, account, goal, near, hours, room) if spot and not why else ""})
        tiles += [{"ga": everyone[pk], "on": True, "crew": 0, "near": False, "seconds": 0, "far": 999, "problem": "sem job de pirataria"}
                  for pk in chosen if pk in everyone and pk not in {a["ga"].pk for a in shown}]
        for tile in tiles:
            tile.update(avatar=avatar_url(tile["ga"]), initials=initials(tile["ga"].name))
        tiles.sort(key=lambda t: (t["far"], t["ga"].name.casefold()))
        going = [t for t in tiles if t["on"]] if chosen else tiles
        if not why:
            free = [t for t in going if not t["problem"]]
            look = ", lendo a ilha antes" if getattr(goal, "seen_at", None) else " agora"
            if free:
                tone, why = "ok", f"{free[0]['ga'].name} pode ir{look}" if len(free) == 1 else f"{len(free)} contas podem ir{look}"
            elif len(going) > 1 and len({t["problem"] for t in going}) == 1:
                tone, why = "off", going[0]["problem"][:1].upper() + going[0]["problem"][1:]
            elif len(going) == 1:
                tone, why = "off", f"{going[0]['ga'].name}: {going[0]['problem']}"
            else:
                tone, why = "off", "Nenhuma das contas escolhidas pode ir agora" if chosen else "Nenhuma conta pode ir agora"
        used = [a for a in shown if not chosen or a["ga"].pk in chosen]
        trips = [t["far"] for t in going if t["far"] < 999]
        rules = _rules(own, used)
        out.append({"map_at": field.dump.captured_at if field.dump else None, "room": room, "climb": _climb(colony, room, min(trips, default=None)),
                    "town": town.get("name") or "", "found_at": getattr(goal, "seen_at", None), "unseen": unseen,
                    "mobile": bool(room and room["mobile"]), "rules": rules, "own": [r for r in rules if r["value"] is not None], "mark": mark, "name": mark.owner_name, "town_name": own.get("town_name", ""), "spot": spot, "map": map_url("%s:%s" % spot, server_id) if spot else "",
                    "score": row.score if row else 0, "place": row.place if row else 0, "listed": listed,
                    "seen_at": row.list_at if row else None, "tone": tone, "why": why, "tiles": tiles,
                    "chosen": [t for t in tiles if t["on"]]})
    order = {"go": 0, "ok": 1, "wait": 2, "off": 3}
    return sorted(out, key=lambda c: (order[c["tone"]], -c["score"], c["name"].casefold()))
