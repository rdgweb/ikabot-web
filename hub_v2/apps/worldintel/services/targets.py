"""N-174: Inteligência > Alvos — the rich targets to raid and the piracy targets, from what the hub already has."""
from __future__ import annotations

import json

from django.utils import timezone

RESOURCES = (("wood", "Madeira", "game/resources/icon_wood.png"), ("wine", "Vinho", "game/resources/icon_wine.png"),
             ("marble", "Mármore", "game/resources/icon_marble.png"), ("crystal", "Cristal", "game/resources/icon_glass.png"),
             ("sulfur", "Enxofre", "game/resources/icon_sulfur.png"))
RAID = 1008
VACATION = "vacation"
PIRACY = 17
TABS = (("open", "Disponíveis", "bi-gem"), ("raiding", "Em saque", "bi-arrow-right-circle"),
        ("vacation", "De férias", "bi-sunglasses"), ("expired", "Vencidos", "bi-hourglass-bottom"), ("ignored", "Ignorados", "bi-eye-slash"))


def _success_q():
    from django.db.models import Q

    return Q(result_status__icontains="sucesso") | Q(result_status__icontains="success")


def _defense(data_json) -> tuple[int, int, list]:
    """(troops, ships, units) from a garrison report: the game lists units by category (naval or not)."""
    from django.templatetags.static import static

    from apps.combat.services.report_parser import unit_icon
    from apps.espionage.api.views import _ID_TO_NAME, _NAME_TO_ID

    troops = ships = 0
    units = []
    for cat in (data_json or {}).get("troops_data") or []:
        if not isinstance(cat, dict):
            continue
        naval = "nava" in f"{cat.get('category_type') or ''} {cat.get('category') or ''}".lower()
        for unit in cat.get("units") or []:
            count = int(unit.get("count") or 0)
            uid = _NAME_TO_ID.get(str(unit.get("name") or "").strip())
            if count <= 0:
                continue
            at_sea = bool(naval or (uid and 200 <= uid < 300))
            if at_sea:
                ships += count
            else:
                troops += count
            icon = unit_icon(uid) if uid else ""
            units.append({"name": _ID_TO_NAME.get(uid, unit.get("name")), "count": count, "naval": at_sea,
                          "icon": static(icon) if icon else ""})
    return troops, ships, sorted(units, key=lambda u: (u["naval"], -u["count"]))


def _own_cities(organization, server_id: str) -> list[tuple[int, int, str, str, str, str, int]]:
    """(x, y, city name, account name, game account id, city id, Sea Chart Archive level) of every city of the organization on that server.
    N-475: not the colonies the piracy founds and leaves behind: a raid never goes out of them."""
    from apps.espionage.services.travel import archive_level
    from apps.game.models import AccountSnapshot
    from apps.jobs.services.eligibility import enabled_game_accounts
    from apps.piracy.hunt import temporary_of

    out = []
    # 20/12: only characters that may act (character, lobby account and agent enabled, not blocked)
    rows = list(AccountSnapshot._base_manager.filter(enabled_game_accounts("game_account__"),
                                                     account__organization=organization,
                                                     game_account__server_id=server_id)
                .values_list("game_account_id", "game_account__name", "cities"))
    temporary = temporary_of([row[0] for row in rows])
    for ga_id, name, cities in rows:
        for city in cities or []:
            if (isinstance(city, dict) and str(city.get("id") or "").isdigit() and city.get("x") is not None and city.get("y") is not None
                    and (str(ga_id), str(city["id"])) not in temporary):
                out.append((int(city["x"]), int(city["y"]), str(city.get("name") or ""), str(name or ""), str(ga_id),
                            str(city.get("id") or ""), archive_level(city)))
    return out


def _accounts_by_trip(own, target) -> list[dict]:
    """Each account's nearest city to the target and the troops' trip from it, nearest account first."""
    import math

    from apps.espionage.services import travel

    by_account: dict[str, list] = {}
    names = {}
    for x, y, city_name, account, ga_id, city_id, archive in own:
        trip = travel.journey_seconds(math.dist((x, y), target), 60, archive)
        by_account.setdefault(ga_id, []).append({"city_id": city_id, "city": city_name, "trip": trip,
                                                 "trip_human": travel.human(trip)})
        names[ga_id] = account
    rows = []
    for ga_id, cities in by_account.items():
        cities.sort(key=lambda c: c["trip"])
        # Keep nearest as the automatic option alongside explicit origins.
        rows.append({"ga_id": ga_id, "account": names[ga_id], **cities[0], "cities": cities})
    return sorted(rows, key=lambda r: r["trip"])


def _gone_cities(organization, server_id: str, dump_city: dict, latest: dict) -> set:
    """N-422: spied cities that a later reading of their island no longer has (deleted accounts leave the map)."""
    from apps.worldintel.models import WorldDump, WorldDumpCity, WorldDumpIsland

    from .shared_map import newest, shared_ids

    dump = newest(organization, server_id) if server_id in shared_ids(organization) else WorldDump.objects.filter(
        account__organization=organization, game_account__server_id=server_id, status="complete").order_by("-captured_at").first()
    if dump is None or not dump_city:
        return set()
    here = set(WorldDumpCity.objects.filter(dump=dump, game_city_id__in=list(dump_city)).values_list("game_city_id", flat=True))
    missing = {cid: row[0] for cid, row in dump_city.items() if cid not in here}
    read = {island: at or dump.captured_at for island, at in WorldDumpIsland.objects.filter(
        dump=dump, island_id__in=set(missing.values())).values_list("island_id", "refreshed_at")} if missing else {}
    return {cid for cid, island in missing.items() if island in read and read[island] > latest[cid].created_at}


def tab_of(target: dict) -> str:
    """N-420: where a target is shown. A city being raided, or in a queue, is always under "Em saque"."""
    if target["state"] == "raiding":
        return "raiding"
    if target["ignored"]:
        return "ignored"
    return "vacation" if target.get("vacation") else "expired" if target["expired"] else "open"


def _raids_under_way(jobs) -> tuple[dict, dict]:
    """({city: [characters raiding it or with it in a queue]}, {city: place in the queue}) of the raids still active."""
    from apps.jobs.services.raid_ships import _inputs

    raiding, waiting = {}, {}
    for raw, name in jobs.filter(status__in=("queued", "scheduled", "running")).values_list("inputs_json", "game_account__name"):
        data = _inputs(raw)
        if data.get("_queue_successor"):
            continue
        raiding.setdefault(str(data.get("target_city_id") or ""), []).append(name or "")
        for position, item in enumerate(data.get("raid_queue") or [], int(data.get("raid_position") or 1) + 1):
            raiding.setdefault(str(item["city"]), []).append(name or "")
            waiting[str(item["city"])] = position
    raiding.pop("", None)
    return raiding, waiting


def raid_targets(organization, server_id: str, *, min_total: int, order: str = "", only_undefended: bool = False,
                 city_ids=None, expired: bool = False, tabs: bool = False) -> dict:
    """The cities with a valid stock reading at or above `min_total` (what our raids since then left, N-417), with their defense, the troops' trip from our
    nearest city, and alert and raid state; richest first (or by one resource, or nearest). Possible multi accounts
    come marked and last. `expired` also takes readings past their validity (a queue already confirmed).
    `tabs` (N-420, the page) also takes what is being raided, whatever its reading, stock and defense, and the readings
    that ran out, however long ago (N-421): a city leaves "Vencidos" only when it is spied again.
    Everything is read in a few queries: the page shows hundreds of targets."""
    from django.templatetags.static import static

    from apps.espionage.api.views import _guess_wall_level_from_city_level
    from apps.espionage.models import RaidAlertSent, SpyReport
    from apps.espionage.services import travel
    from apps.espionage.services.loot import looted_since, remaining
    from apps.jobs.models import Job
    from apps.worldintel.models import PlayerMark, WorldDumpCity
    from apps.jobs.services.eligibility import shown_records

    from .marks import friends, is_marked, marked

    now = timezone.now()
    latest = {}
    from apps.espionage.services.sharing import readings

    from .shared_map import rows_of

    reports = readings(organization, server_id).filter(shown_records(), mission_id=5)
    jobs = Job.objects.filter(action_code=RAID, game_account__server_id=server_id, account__organization=organization)
    raiding, waiting = _raids_under_way(jobs)
    if not (tabs or expired):
        reports = reports.filter(expires_at__gt=now)
    if city_ids is not None:
        reports = reports.filter(target_city_id__in=city_ids)
    for report in (reports
                   .filter(_success_q()).select_related("game_account__account").order_by("created_at", "pk")
                   .only("game_account__name", "game_account__account__organization_id", "report_id", "target_city_id", "target_city_name", "target_owner", "target_owner_id", "target_x", "target_y",
                         "data_json", "date_str", "created_at", "expires_at")):
        latest[report.target_city_id] = report
    loot = looted_since(organization, server_id, latest)
    left = {cid: remaining(r.data_json, loot.get(cid)) for cid, r in latest.items()}
    rows = [(cid, r, sum(left[cid].values()), left[cid]) for cid, r in latest.items()]
    rows = [row for row in rows if row[2] >= min_total or (tabs and row[0] in raiding)]
    ids = [row[0] for row in rows]

    from apps.espionage.services.garrison import adjusted_garrisons, latest_garrisons
    spied = latest_garrisons(organization, server_id, ids)
    garrison = adjusted_garrisons(organization, server_id, spied)
    dump_city = {cid: (island, level, ally, state, read_at or taken_at) for cid, island, level, ally, state, read_at, taken_at in WorldDumpCity.objects.filter(
        rows_of(organization), game_city_id__in=ids, dump__game_account__server_id=server_id).order_by("dump__captured_at")
        .values_list("game_city_id", "island__island_id", "level", "ally_tag", "state", "island__refreshed_at",
                     "dump__captured_at")}
    gone = _gone_cities(organization, server_id, dump_city, latest)
    # Job creation alone does not mean that the agent sent an army.
    from apps.jobs.models import JobLog

    raided = {}

    def target_of(raw):
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return ""
        return str(data.get("target_city_id") or "") if isinstance(data, dict) else ""

    if ids:
        since = min(latest[cid].created_at for cid in ids)
        sent_logs = JobLog.objects.filter(job__in=jobs, created_at__gte=since,
                                          message__startswith="[Raid] Exército enviado.").order_by("created_at")
        for sent_at, raw, name in sent_logs.values_list("created_at", "job__inputs_json", "job__game_account__name"):
            cid = target_of(raw)
            if cid in latest:
                raided[cid] = (sent_at, name or "")
    alerts = {r.target_city_id: r for r in RaidAlertSent.objects.filter(
        target_city_id__in=ids, game_account__server_id=server_id, game_account__account__organization=organization)}
    ignored_cities, ignored_ids, ignored_names, ignored_tags = {}, {}, {}, {}
    for rule in PlayerMark.objects.filter(organization=organization, server_id=server_id,
                                         kind__in=(PlayerMark.KIND_IGNORE_PLAYER, PlayerMark.KIND_IGNORE_TAG,
                                                   PlayerMark.KIND_IGNORE_CITY)):
        if rule.kind == PlayerMark.KIND_IGNORE_CITY:
            ignored_cities[rule.owner_id] = rule
        elif rule.kind == PlayerMark.KIND_IGNORE_PLAYER:
            if rule.owner_id:
                ignored_ids[rule.owner_id] = rule
            ignored_names[rule.owner_name.strip().casefold()] = rule
        else:
            ignored_tags[rule.owner_name.strip().casefold()] = rule
    multi = marked(organization, server_id, "multi")
    mates = friends(organization, server_id)
    own = _own_cities(organization, server_id)

    out = []
    for city_id, report, total, data in rows:
        if city_id in gone and not (tabs and city_id in raiding):
            continue
        if is_marked(report.target_owner_id, report.target_owner, mates):
            continue                                                  # N-412: a friend is never a target
        shared = report.game_account.account.organization_id != organization.pk       # N-423: nothing of who spied is shown
        defense, changes = garrison.get(city_id, ({}, ""))
        troops, ships, units = _defense(defense)
        # A city whose garrison was never spied is unknown, not undefended.
        if only_undefended and (troops or ships or city_id not in spied) and not (tabs and city_id in raiding):
            continue
        accounts = _accounts_by_trip(own, (report.target_x, report.target_y)) if own and None not in (report.target_x, report.target_y) else []
        trip = accounts[0]["trip"] if accounts else 0
        origin = f"{accounts[0]['city']} ({accounts[0]['account']})" if accounts else ""
        island, level, ally, seen_state, seen_at = dump_city.get(city_id, ("", 0, "", "", None))
        sent = alerts.get(city_id)
        reasons = []
        player = ignored_ids.get(str(report.target_owner_id)) or ignored_names.get(report.target_owner.strip().casefold())
        if player and player.owner_id and report.target_owner_id and player.owner_id != str(report.target_owner_id):
            player = None
        for label, rule in (("Cidade", ignored_cities.get(str(city_id))), ("Jogador", player),
                            ("Aliança", ignored_tags.get((ally or "").strip().casefold()))):
            if rule:
                reasons.append({"label": label, "pk": str(rule.pk)})
        if sent and sent.ignored_report_id and sent.ignored_report_id.split("+")[0] == report.report_id:
            reasons.append({"label": "Relatório", "alert": str(sent.pk), "report": sent.ignored_report_id})
        ignored = bool(reasons)
        taken = loot.get(city_id)
        spied_stock = remaining(report.data_json, None)
        spied_total = sum(spied_stock.values())
        last_raid = raided.get(str(city_id))
        raided_after = bool(last_raid and last_raid[0] >= report.created_at)
        if taken and not raided_after:                  # a raid made in the game: only its combat report is known
            last_raid, raided_after = (taken.last_at, ""), True
        state = "raiding" if city_id in raiding else "raided" if raided_after else (
            "ignored" if ignored else "alerted" if sent and sent.last_alerted_at else "new")
        out.append({
            "city_id": city_id, "island_id": island, "name": report.target_city_name,
            "owner": report.target_owner, "owner_id": report.target_owner_id, "ally": ally or "",
            "coords": f"{report.target_x}:{report.target_y}" if report.target_x is not None else "",
            "total": total, "spied": spied_total, "looted": spied_total - total, "raids": taken.raids if taken else 0,
            "looted_at": taken.last_at if taken else None, "read_at": report.created_at, "expires_at": report.expires_at,
            "resources": [{"key": key, "label": label, "icon": static(icon), "amount": data[key],
                           "looted": spied_stock[key] - data[key],
                           "looted_share": round(100 * (spied_stock[key] - data[key]) / spied_stock[key]) if spied_stock[key] else 0,
                           "share": round(100 * spied_stock[key] / spied_total) if spied_total else 0}
                          for key, label, icon in RESOURCES],
            "troops": troops, "ships": ships, "units": units,
            "garrison_at": spied[city_id].created_at if city_id in spied else None,
            "defense_changes": changes,
            "wall": _guess_wall_level_from_city_level(level) if level else None,
            "trip": trip, "trip_human": travel.human(trip) if trip else "", "origin": origin, "accounts": accounts,
            "report_pk": "" if shared else str(report.pk), "scout": "" if shared else report.game_account.name, "shared": shared,
            "queue_position": waiting.get(city_id), "raiding_by": ", ".join(dict.fromkeys(filter(None, raiding.get(city_id, [])))),
            "expired": bool(report.expires_at and report.expires_at <= now),
            "vacation": seen_state == VACATION, "seen_at": seen_at,
            "ignored": ignored, "ignore_reasons": reasons, "state": state, "multi": is_marked(report.target_owner_id, report.target_owner, multi),
            "raided_at": last_raid[0] if raided_after else None, "raided_by": last_raid[1] if raided_after else "",
        })
    if order == "near":
        out.sort(key=lambda t: (t["multi"], t["trip"] or 10 ** 9))
    elif order:
        out.sort(key=lambda t: (t["multi"], -next(r["amount"] for r in t["resources"] if r["key"] == order)))
    else:
        out.sort(key=lambda t: (t["multi"], -t["total"]))
    return {"targets": out, "count": len(out), "gone": gone}


# what the list can be sorted by, with the direction each one starts in
SORTS = [("", "Estoque total"), *((key, label) for key, label, _icon in RESOURCES), ("near", "Distância"),
         ("weak", "Defesa"), ("read", "Data da espionagem"), ("expires", "Validade"), ("owner", "Jogador"), ("ally", "Aliança")]


SORT_LAYERS = 3
STEPS = [n * 10 ** power for power in range(3, 9) for n in (1, 2, 5)]


def sort_layers(by: str = "", direction: str = "") -> list[tuple[str, bool]]:
    """N-475: what the list is sorted by, one layer after the other: "near,marble" and ",rev" are the nearest first and, of
    these, the ones with less marble."""
    ways, out = direction.split(","), []
    for n, key in enumerate(by.split(",")):
        if key in dict(SORTS) and key not in [k for k, _reverse in out]:
            out.append((key, n < len(ways) and ways[n] == "rev"))
    return out[:SORT_LAYERS] or [("", False)]


def sort_targets(targets: list, layers=(("", False),)) -> list:
    """Best to raid first (richest, nearest, weakest, freshest, soonest to expire, A to Z); ``reverse`` flips a layer.
    What is unknown and the multi accounts stay at the end either way. Ties go to the richest.
    A layer with another one after it compares in steps (hours of trip, days, 1-2-5 of stock): the exact values are never
    the same, and the next layer would change nothing."""
    from bisect import bisect_right

    def value(t, by):
        if by == "near":
            return t["trip"] or None
        if by == "weak":
            return t["troops"] + t["ships"] if t["garrison_at"] else None
        if by == "read":
            return -t["read_at"].timestamp()
        if by == "expires":
            return t["expires_at"].timestamp() if t["expires_at"] else None
        if by in ("owner", "ally"):
            return (t[by] or "").strip().casefold() or None
        if by:
            return -next(r["amount"] for r in t["resources"] if r["key"] == by)
        return -t["total"]

    def step(t, by):
        found = value(t, by)
        if found is None or by in ("weak", "owner", "ally"):
            return found
        if by == "near":
            return -(-found // 3600)
        if by in ("read", "expires"):
            return found // 86400
        return -bisect_right(STEPS, -found)

    rows = sorted(targets, key=lambda t: -t["total"])
    for place, (by, reverse) in reversed(list(enumerate(layers))):
        rank = value if place == len(layers) - 1 else step
        known = sorted((t for t in rows if rank(t, by) is not None), key=lambda t: rank(t, by), reverse=reverse)
        rows = known + [t for t in rows if rank(t, by) is None]
    return [t for t in rows if not t["multi"]] + [t for t in rows if t["multi"]]


def piracy_overview(organization, server_id: str) -> dict:
    """Each account's pirate fortress ranking (from its piracy job) and the players marked as piracy targets,
    with whether they show up in any ranking now."""
    from apps.jobs.models import Job

    from .marks import friends, is_marked, marks_of

    mates = friends(organization, server_id)
    accounts, seen_players = [], {}
    now = int(timezone.now().timestamp())
    for job in (Job.objects.filter(action_code=PIRACY, status__in=("queued", "scheduled", "running"),
                                   game_account__server_id=server_id).select_related("game_account").order_by("game_account__name")):
        try:
            inputs = json.loads(job.inputs_json or "{}")
        except ValueError:
            continue
        left = int(inputs.get("piracy_highscore_time_left") or 0)
        read_at = int(inputs.get("piracy_highscore_updated_at") or 0)
        entries = inputs.get("piracy_highscore_entries") if isinstance(inputs.get("piracy_highscore_entries"), list) else []
        for entry in entries:
            seen_players.setdefault(str(entry.get("player_name") or "").casefold(), []).append(job.game_account.name)
        accounts.append({
            "name": job.game_account.name, "job_id": str(job.pk),
            "self": inputs.get("piracy_highscore_self") or {}, "entries": entries[:10],
            "left": max(0, left - (now - read_at)) if left and read_at else 0,
            "final_phase": bool(inputs.get("piracy_final_phase_active")),
        })
    picked = [{"name": m.owner_name, "owner_id": m.owner_id, "in_ranking": seen_players.get(m.owner_name.casefold(), [])}
              for m in marks_of(organization, server_id, "pirate_target") if not is_marked(m.owner_id, m.owner_name, mates)]
    return {"accounts": accounts, "picked": picked}


def target_who_options(targets: list[dict], text: str, limit: int = 8) -> dict:
    """Cities, players and alliances among the raid targets whose name, coordinates or tag hold the text (the Alvos search)."""
    text = (text or "").strip()[:40].casefold()
    if not text:
        return {"tags": [], "players": [], "cities": []}
    tags: dict[str, int] = {}
    players: dict[str, list] = {}
    cities = []
    for t in targets:
        name = str(t.get("name") or "")
        if t.get("city_id") and (text in name.casefold() or text.strip("[]") == t.get("coords")):
            cities.append(t)
        ally = str(t.get("ally") or "")
        if ally and text in ally.casefold():
            tags[ally] = tags.get(ally, 0) + 1
        owner = str(t.get("owner") or "")
        if owner and text in owner.casefold():
            key = str(t.get("owner_id") or owner)
            players.setdefault(key, [key, owner, ally, 0])[3] += 1
    return {"tags": sorted(tags.items(), key=lambda x: (-x[1], x[0].casefold()))[:limit],
            "players": [tuple(p) for p in sorted(players.values(), key=lambda p: (-p[3], p[1].casefold()))[:limit]],
            "cities": sorted(cities, key=lambda t: (not t["name"].casefold().startswith(text), t["name"].casefold()))[:limit]}


def target_matches(target: dict, who: list[str]) -> bool:
    """`who` = ["tag:ABC", "player:123", "city:88"]: the target is one of them or belongs to one (empty = all)."""
    if not who:
        return True
    ally = str(target.get("ally") or "").casefold()
    owner = str(target.get("owner_id") or target.get("owner") or "")
    for item in who:
        kind, _, value = item.partition(":")
        if kind == "tag" and value and value.casefold() == ally:
            return True
        if kind == "player" and value and value == owner:
            return True
        if kind == "city" and value and value == str(target.get("city_id") or ""):
            return True
    return False
