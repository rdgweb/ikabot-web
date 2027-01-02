"""N-441: the daily ranking of capture points, put together from what each account of the organization reads.

The game publishes one list a day, at the hour the round ends, and shows each account only the ten places around its
own. So a player missing from the list of the day is out of sight, not gone: it may have gone up as well as down.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone as datetime_timezone

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import PiracyRank

DAY = 24 * 3600
KEEP_DAYS = 90
TOP = 50                    # the places that win a prize
LATE = 15 * 60              # right after the hour the game may still show the list of the day before
OUT_OF_SIGHT_LISTS = 3      # someone seen in the last lists but not in this one is still worth showing
COLONY_LEVEL = 2            # the fortress of a colony founded to raid goes up to this level


def list_time(read_at: int, time_left: int) -> tuple[datetime, datetime] | None:
    """(when the list seen at `read_at` was published, when the round ends)."""
    if read_at <= 0 or time_left <= 0:
        return None
    ends = (read_at + time_left + 300) // 600 * 600           # the clock of the game comes a few seconds short
    published = ends - math.ceil((ends - read_at) / DAY) * DAY
    return tuple(datetime.fromtimestamp(t, datetime_timezone.utc) for t in (published, ends))


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def record(game_account, highscore: dict) -> int:
    """Keeps one reading; how many lines were written (0 when the hub already had them all)."""
    organization = getattr(game_account.account, "organization", None)
    read_at = _number(highscore.get("updated_at"))
    when = list_time(read_at, _number(highscore.get("time_left")))
    if organization is None or when is None:
        return 0
    list_at, ends = when
    seen = {}
    for entry in highscore.get("entries") or []:
        if isinstance(entry, dict) and entry.get("avatar_id") and _number(entry.get("place")) and _number(entry.get("score")):
            seen[str(entry["avatar_id"])[:32]] = entry
    if not seen:
        return 0
    server_id = game_account.server_id
    rows = PiracyRank._base_manager.filter(organization=organization, server_id=server_id)
    if read_at - list_at.timestamp() < LATE:
        before = dict(rows.filter(list_at=list_at - timedelta(days=1), avatar_id__in=seen).values_list("avatar_id", "score"))
        if before and all(before.get(k) == _number(e["score"]) for k, e in seen.items()):
            return 0
    have = {r.avatar_id: r for r in rows.filter(list_at=list_at, avatar_id__in=seen)}
    if not have and not rows.filter(list_at=list_at).exists():
        rows.filter(list_at__lt=list_at - timedelta(days=KEEP_DAYS)).delete()
    read = datetime.fromtimestamp(read_at, datetime_timezone.utc)
    new, changed = [], []
    for avatar_id, entry in seen.items():
        values = {"place": _number(entry["place"]), "score": _number(entry["score"]),
                  "player_name": str(entry.get("player_name") or "")[:128],
                  "city_id": str(entry.get("target_city_id") or "")[:32],
                  "island_id": str(entry.get("target_island_id") or "")[:32]}
        row = have.get(avatar_id)
        if row is None:
            new.append(PiracyRank(organization=organization, server_id=server_id, list_at=list_at, round_ends=ends,
                                  avatar_id=avatar_id, read_by=game_account, read_at=read, **values))
        elif row.read_at < read and any(getattr(row, k) != v for k, v in values.items()):
            # the last day of the round: the game renews the list every half hour
            for key, value in values.items():
                setattr(row, key, value)
            row.read_at, row.read_by = read, game_account
            changed.append(row)
    with transaction.atomic():
        PiracyRank._base_manager.bulk_create(new, ignore_conflicts=True)
        if changed:
            PiracyRank._base_manager.bulk_update(changed, ["place", "score", "player_name", "city_id", "island_id", "read_at", "read_by"])
    return len(new) + len(changed)


# ── the page ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _fortresses(organization, server_id: str) -> list[dict]:
    """The pirate fortresses of the organization's accounts, with the reach (one island a level)."""
    from apps.game.models import AccountSnapshot
    from apps.jobs.services.eligibility import enabled_game_accounts

    found = []
    for name, ga_id, cities in (AccountSnapshot._base_manager
                                .filter(enabled_game_accounts("game_account__"), account__organization=organization,
                                        game_account__server_id=server_id)
                                .values_list("game_account__name", "game_account_id", "cities")):
        for city in cities if isinstance(cities, list) else ():
            if not isinstance(city, dict):
                continue
            level = max([_number(b.get("level")) for b in city.get("buildings") or []
                         if isinstance(b, dict) and b.get("building") == "pirateFortress"] or [0])
            if level and city.get("x") and city.get("y"):
                found.append({"account": name, "account_id": str(ga_id), "city": city.get("name") or "",
                              "level": level, "x": _number(city["x"]), "y": _number(city["y"])})
    return found


def _world(dump, rows, near: bool = True) -> tuple[dict, dict, dict]:
    """({island id: (x, y)}, {town id: town}, {(x, y): colony level needed to raid from the nearest free spot})."""
    from apps.worldintel.models import WorldDumpCity, WorldDumpIsland

    if dump is None:
        return {}, {}, {}
    towns = {c["game_city_id"]: c for c in WorldDumpCity._base_manager.filter(
        dump=dump, game_city_id__in={r.city_id for r in rows if r.city_id}).values(
        "game_city_id", "name", "level", "ally_tag", "owner_id", "state", "island__x", "island__y")}
    spots = {str(i): (x, y) for i, x, y in WorldDumpIsland._base_manager.filter(
        dump=dump, island_id__in={r.island_id for r in rows if r.island_id}).values_list("island_id", "x", "y")}
    if not near:
        return spots, towns, {}
    wanted = set(spots.values())
    key = f"piracy441:free:{dump.pk}:{hash(frozenset(wanted))}"
    near = cache.get(key)
    if near is None:
        around = {(x + i, y + j) for x, y in wanted for i in range(-COLONY_LEVEL, COLONY_LEVEL + 1)
                  for j in range(-COLONY_LEVEL, COLONY_LEVEL + 1) if math.hypot(i, j) <= COLONY_LEVEL}
        islands = {pk: (x, y) for pk, x, y in WorldDumpIsland._base_manager.filter(
            dump=dump, x__in={x for x, _ in around}).values_list("pk", "x", "y") if (x, y) in around}
        free = {islands[pk] for pk in WorldDumpCity._base_manager.filter(
            island_id__in=list(islands), type__in=("empty", "buildplace")).exclude(position__in=(0, 17))
            .values_list("island_id", flat=True).distinct()}
        near = {}
        for spot in wanted:
            gap = min((math.dist(spot, f) for f in free), default=99)
            if gap <= COLONY_LEVEL:
                near[spot] = max(1, math.ceil(gap))
        cache.set(key, near, 10 * 60)
    return spots, towns, near


def alliance_of(dump, organization, server_id: str) -> dict:
    """{character id: the tag of its alliance ("" for none)}; a character that the map does not show is left out.
    N-455: what the character itself read after that map comes first."""
    from apps.jobs.services.eligibility import enabled_game_accounts
    from apps.accounts.models import GameAccount
    from apps.game.models import AccountSnapshot
    from apps.worldintel.models import WorldDumpCity

    if dump is None:
        return {}
    names = dict(GameAccount._base_manager.filter(enabled_game_accounts(), account__organization=organization,
                                                  server_id=server_id).values_list("pk", "name"))
    tags = {name.casefold(): tag for name, tag in WorldDumpCity._base_manager.filter(
        dump=dump, owner_name__in=list(names.values())).values_list("owner_name", "ally_tag")}
    out = {pk: tags[name.casefold()] for pk, name in names.items() if name.casefold() in tags}
    for pk, base in AccountSnapshot._base_manager.filter(game_account__in=list(names)).values_list("game_account_id", "base_snapshot"):
        read = (base or {}).get("alliance") if isinstance(base, dict) else None
        at = parse_datetime(str(read.get("updated_at") or "")) if isinstance(read, dict) and "tag" in read else None
        if at and timezone.is_aware(at) and at > dump.captured_at:
            out[pk] = str(read["tag"] or "")
    return out


def _own_names(organization, server_id: str) -> set[str]:
    from apps.accounts.models import GameAccount

    return {n.casefold() for n in GameAccount._base_manager.filter(
        account__organization=organization, server_id=server_id).values_list("name", flat=True)}


def sides(organization, server_id: str, dump, towns: dict):
    """A function that says of a line of the list: mine, friend, multi, ally or "" (somebody that can be raided).
    N-452: an ally is one only for the accounts of that alliance: see alliance_of."""
    from apps.worldintel.services.marks import friends, is_marked, marked

    own, allies = _own_names(organization, server_id), set(alliance_of(dump, organization, server_id).values()) - {""}
    mates, multi = friends(organization, server_id), marked(organization, server_id, "multi")

    def side(row) -> str:
        if row.player_name.casefold() in own:
            return "mine"
        if is_marked(row.avatar_id, row.player_name, mates):
            return "friend"
        if is_marked(row.avatar_id, row.player_name, multi):
            return "multi"
        return "ally" if (towns.get(row.city_id) or {}).get("ally_tag") in allies else ""
    return side


def picked(organization, server_id: str):
    """A function that says whether a line is a player marked by hand as a piracy target."""
    from apps.worldintel.services.marks import is_marked, marked

    marks = marked(organization, server_id, "pirate_target")
    return lambda row: is_marked(row.avatar_id, row.player_name, marks)


def targeting(organization, server_id: str):
    """N-469: a function (player id, name) -> (the accounts chosen to go for a marked player, empty when any of them may;
    the rules of its own)."""
    from apps.worldintel.services.marks import _norm, is_marked, mark_accounts, marks_of

    from .hunt import own_rules

    marks = list(marks_of(organization, server_id, "pirate_target"))
    chosen = mark_accounts(marks) if marks else {}
    known = [(({str(m.owner_id)} if m.owner_id else set(), {_norm(m.owner_name)}), (frozenset(chosen.get(m.pk) or ()), own_rules(m.rules)))
             for m in marks]
    return lambda avatar_id, name: next((found for who, found in known if is_marked(avatar_id, name, who)), (frozenset(), {}))


def _trail(lists, mine: dict, top: int) -> list[dict]:
    """One bar for each list of the round (empty where the player was out of sight)."""
    out = []
    for when in lists:
        row = mine.get(when)
        out.append({"at": when, "place": row.place if row else 0, "score": row.score if row else 0,
                    "h": max(8, round(100 * row.score / top)) if row and top else 0})
    return out


def _parse_day(text, lists):
    for when in lists:
        if timezone.localtime(when).strftime("%Y-%m-%d") == text:
            return when
    return lists[-1]


def board(organization, server_id: str, dump=None, day: str = "") -> dict:
    """The list of a day with who went up and down since the last time each one was seen, who is out of sight, the
    top places seen, and who can raid whom."""
    from apps.worldintel.services.changes import map_url

    rows = list(PiracyRank._base_manager.filter(organization=organization, server_id=server_id).order_by("list_at", "place"))
    if not rows:
        return {}
    ends = rows[-1].round_ends
    rows = [r for r in rows if r.round_ends == ends]
    lists = sorted({r.list_at for r in rows})
    chosen = _parse_day(day, lists)
    past = [w for w in lists if w <= chosen]
    players: dict[str, dict] = {}
    for r in rows:
        if r.list_at <= chosen:
            players.setdefault(r.avatar_id, {})[r.list_at] = r
    own_names = _own_names(organization, server_id)
    now_rows = [r for r in rows if r.list_at == chosen]
    recent = set(past[-1 - OUT_OF_SIGHT_LISTS:-1])
    lost = [max(seen.values(), key=lambda r: r.list_at) for seen in players.values() if chosen not in seen]
    lost = [r for r in lost if r.list_at in recent and r.place <= 2 * TOP and r.player_name.casefold() not in own_names]
    spots, towns, near = _world(dump, now_rows + lost)
    forts = _fortresses(organization, server_id)
    side, is_picked = sides(organization, server_id, dump, towns), picked(organization, server_id)
    target = targeting(organization, server_id)
    peak = max((r.score for r in now_rows), default=0)
    in_tag = {str(pk): tag for pk, tag in alliance_of(dump, organization, server_id).items()}

    def line(r) -> dict:
        town = towns.get(r.city_id) or {}
        spot = spots.get(r.island_id) or ((town["island__x"], town["island__y"]) if town else None)
        seen = players[r.avatar_id]
        before = [seen[w] for w in past if w in seen and w < r.list_at]
        last = before[-1] if before else None
        who, allied = side(r), False
        if who == "ally" and any(tag != town["ally_tag"] for tag in in_tag.values()):
            who, allied = "", True                                   # N-452: the accounts out of that alliance may go
        reach = []
        if spot and not who:
            only = {str(pk) for pk in target(r.avatar_id, r.player_name)[0]}
            able = [f for f in forts if (not allied or in_tag.get(f["account_id"], town["ally_tag"]) != town["ally_tag"])
                    and (not only or str(f["account_id"]) in only)]
            reach = sorted(({**f, "gap": round(math.dist(spot, (f["x"], f["y"])), 1)} for f in able), key=lambda f: f["gap"])
            reach = [f for f in reach if f["gap"] <= f["level"]]
        return {"row": r, "name": r.player_name, "place": r.place, "score": r.score, "who": who, "allied": allied,
                "width": round(100 * r.score / peak, 1) if peak else 0,
                "ally": town.get("ally_tag") or "", "town": town.get("name") or "", "vacation": town.get("state") == "vacation",
                "spot": spot, "map": map_url("%s:%s" % spot, server_id) if spot else "", "picked": is_picked(r),
                "last": last, "stale": bool(last and len(past) > 1 and last.list_at != past[-2]),
                "gain": r.score - last.score if last else None, "climb": last.place - r.place if last else None,
                "reach": reach, "colony": 0 if who or reach else near.get(spot, 0),
                "trail": _trail(past, seen, max(x.score for x in seen.values()))}

    lines = [line(r) for r in now_rows]
    shown, last_place = [], None
    for item in lines:
        if last_place is not None and item["place"] > last_place + 1:
            shown.append({"gap_from": last_place + 1, "gap_to": item["place"] - 1})
        shown.append(item)
        last_place = max(item["place"], last_place or 0)
    by_place = {}
    for item in lines:
        if item["place"] <= TOP and by_place.get(item["place"], {}).get("who") != "mine":
            by_place[item["place"]] = item
    strip = [{"n": n, "who": (by_place[n]["who"] or "seen") if n in by_place else "", "name": by_place[n]["name"] if n in by_place else "",
              "score": by_place[n]["score"] if n in by_place else 0} for n in range(1, TOP + 1)]
    mine = [item for item in lines if item["who"] == "mine"]
    there = {item["name"].casefold() for item in mine}
    absent = {}
    for f in sorted(forts, key=lambda f: -f["level"]):
        if f["account"].casefold() not in there:
            absent.setdefault(f["account"], f["level"])
    targets = [item for item in lines if not item["who"]]
    now = timezone.now()
    return {"lists": lists, "chosen": chosen, "latest": chosen == lists[-1], "ends": ends,
            "ends_in": max(0, int((ends - now).total_seconds())),
            "next_in": max(0, int((lists[-1] + timedelta(days=1) - now).total_seconds())) if now < ends else 0,
            "lines": shown, "count": len(lines), "strip": strip, "seen": sum(1 for s in strip if s["who"]), "top": TOP,
            "mine": mine, "absent": [{"name": k, "level": v} for k, v in absent.items()],
            "lost": sorted((line(r) for r in lost), key=lambda i: -i["score"]),
            "totals": {"all": len(lines), "reach": sum(1 for i in targets if i["reach"]),
                       "colony": sum(1 for i in targets if i["colony"]), "picked": sum(1 for i in lines if i["picked"])}}
