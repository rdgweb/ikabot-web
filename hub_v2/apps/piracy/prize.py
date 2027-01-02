"""N-449: the prize of the round of capture points, and what is done for it in its last hours.

When the round ends, each city of an account among the 50 first receives, of EVERY resource, the safe amount of its
warehouses (480 for each level, plus the 100 of the town hall) times the multiplier of the place. Checked in the game in
the round of 13/12/2026. Whether the Temple of Athena, which raises the safe amount, raises the prize too is not known:
it is kept for the last hours, activated then, and what each city received tells.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from . import hunt
from .models import PiracyColony, PiracyPrize, PiracyRank

logger = logging.getLogger(__name__)

ATHENA = "Templo de Atena"
SAFE_LEVEL, SAFE_TOWN = 480, 100
FIRST = {1: 2.75, 2: 2.5, 3: 2.25, 4: 2, 5: 1.75, 6: 1.5, 7: 1.375, 8: 1.25, 9: 1.125, 10: 1}
LAST_PLACE = 50
RESOURCES = (("wood", "Madeira"), ("wine", "Vinho"), ("marble", "Mármore"), ("crystal", "Cristal"), ("sulfur", "Enxofre"))
LIST_EVERY = 240                               # seconds between two looks at the accounts
WAIT_ATHENA = timedelta(minutes=30)            # the notice goes out by then, whatever happened to the activation
PAID_FROM, PAID_UNTIL = timedelta(minutes=2), timedelta(hours=4)     # after the end: when the prize shows in the readings
GIVE_UP = timedelta(hours=12)
REGENERATION = timedelta(days=5)               # when the temple does not tell
COLONY_GOLD = 9000
NOT_FOUNDED = (PiracyColony.WAITING, PiracyColony.FAILED)


def colony_cost(colonies) -> dict:
    """What was spent on them: the settlers, what they take for the fortress and what was sent later to raise it."""
    cost = {"gold": 0, "wood": 0, "marble": 0}
    for colony in colonies:
        cost["gold"] += COLONY_GOLD
        first = hunt.COLONY_GOODS[min(max(colony.wanted_level, 1), max(hunt.COLONY_GOODS))]
        for goods in [first] + [goods for level, goods in hunt.LEVEL_GOODS.items() if level <= colony.level]:
            for key, value in goods.items():
                cost[key] += value
    return cost


def multiplier(place) -> float:
    if not place or place > LAST_PLACE:
        return 0
    return FIRST.get(place) or (0.875 if place <= 20 else 0.75 if place <= 30 else 0.5)


def _int(value) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def safe_amount(city: dict, more: float = 0) -> int:
    """What the warehouses of the city keep safe of each resource; `more` is what Athena adds (4 for +400%)."""
    levels = sum(_int(b.get("level")) for b in city.get("buildings") or [] if isinstance(b, dict) and b.get("building") == "warehouse")
    return int(levels * SAFE_LEVEL * (1 + more)) + SAFE_TOWN


def _cities(game_account) -> tuple[list[dict], dict]:
    from apps.game.models import AccountSnapshot

    snapshot = AccountSnapshot._base_manager.filter(game_account=game_account).order_by("-updated_at").first()
    cities = snapshot.cities if snapshot and isinstance(snapshot.cities, list) else []
    return [c for c in cities if isinstance(c, dict)], (snapshot.base_snapshot if snapshot else None) or {}


def athena_of(cities: list[dict]) -> dict | None:
    """The account's Temple of Athena: the town, whether it can be activated now, what it adds and how long it needs."""
    found = None
    for city in cities:
        state = city.get("miracle_state") or {}
        if not str(state.get("wonder_name") or "").startswith(ATHENA):
            continue
        more = re.search(r"(\d+)\s*%", str(state.get("wonder_effect") or ""))
        ready = str(state.get("activate_state") or "").lower() == "enabled"
        item = {"city_id": str(city.get("id")), "city_name": str(city.get("name") or ""), "ready": ready,
                "more": _int(more[1]) / 100 if more else 0, "again": _again(state)}
        if found is None or (ready and not found["ready"]):
            found = item
    return found


def _again(state: dict) -> timedelta:
    """From one activation until it can be activated again."""
    text = str(state.get("cooldown_text") or "")
    if not text.startswith("Regeneração"):
        return REGENERATION
    total = timedelta()
    for part in (text, str(state.get("duration_text") or "")):
        for number, unit in re.findall(r"(\d+)\s*([DdHh])", part):
            total += timedelta(days=int(number)) if unit.lower() == "d" else timedelta(hours=int(number))
    return total or REGENERATION


def _listed(game_account, now) -> list:
    """The last list of the round that is running."""
    rows = PiracyRank._base_manager.filter(organization=game_account.account.organization, server_id=game_account.server_id, round_ends__gt=now)
    newest = rows.order_by("-list_at").values_list("list_at", flat=True).first()
    return list(rows.filter(list_at=newest).order_by("place")) if newest else []


def _by_points(listed: list, points: int) -> tuple[int, bool]:
    """(place that these points would have in the list, whether it may be better: nobody saw the places above)."""
    steps = {r.place: r.score for r in listed}
    for place in range(min(steps), 101):
        if (hunt.score_at(steps, place) or 0) <= points:
            return place, place == min(steps) and place > 1
    return 0, False


def forecast(game_account, points: int, now=None) -> dict | None:
    """The prize that the account would receive with the place it has, city by city and resource by resource."""
    now = now or timezone.now()
    listed = _listed(game_account, now)
    cities, base = _cities(game_account)
    if not listed or not cities:
        return None
    mine = next((r.place for r in listed if r.player_name.casefold() == game_account.name.casefold()), 0)
    reached, maybe = _by_points(listed, points)
    told = next((r.score for r in listed if r.place == mine), 0) if mine else 0
    # the list, or what these points would give in it: also when they were lost or converted since it came out
    place = mine if 0 < mine <= LAST_PLACE and points >= told else reached
    times = multiplier(place)
    if not times:
        return None
    athena = athena_of(cities)
    towns, total_more = [], 0
    rows = {key: {"key": key, "name": name, "have": 0, "prize": 0, "lost": 0} for key, name in RESOURCES}
    for city in cities:
        each, room = int(safe_amount(city) * times), _int(city.get("warehouse_capacity"))
        lost = 0
        for key, row in rows.items():
            have = _int(city.get(key))
            over = max(0, have + each - room) if room else 0
            row["have"], row["prize"], row["lost"] = row["have"] + have, row["prize"] + each, row["lost"] + over
            lost += over
        towns.append({"id": str(city.get("id")), "name": str(city.get("name") or ""), "each": each, "lost": lost})
        total_more += int(safe_amount(city, athena["more"]) * times) * len(RESOURCES) if athena else 0
    for row in rows.values():
        row["after"] = row["have"] + row["prize"] - row["lost"]
    ends = listed[0].round_ends
    founded = list(PiracyColony._base_manager.filter(game_account=game_account, created_at__gte=hunt._round_start(ends)).exclude(status__in=NOT_FOUNDED))
    colonies, cost = len(founded), colony_cost(founded)
    total, lost = sum(r["prize"] for r in rows.values()), sum(r["lost"] for r in rows.values())
    return {"place": place, "listed": mine, "reached": reached, "maybe_better": maybe, "list_at": listed[0].list_at, "ends": ends,
            "points": points, "times": times, "percent": f"{times * 100:g}".replace(".", ","), "rows": list(rows.values()),
            "cities": sorted(towns, key=lambda t: -t["each"]), "total": total, "lost": lost, "have": sum(r["have"] for r in rows.values()),
            "after": sum(r["after"] for r in rows.values()), "colonies": colonies, "cost": cost,
            "profit": total - lost - cost["wood"] - cost["marble"], "athena": athena, "with_athena": total_more,
            "ambrosia": base.get("ambrosia")}


# ── the Temple of Athena is kept for the end ───────────────────────────────────────────────────────────────────────

def _job(game_account):
    from apps.jobs.models import Job

    return Job._base_manager.filter(game_account=game_account, action_code=17, status__in=("queued", "running", "scheduled")).order_by("-created_at").first()


def keeps_athena(game_account, now=None) -> bool:
    """An activation now would leave the account without Athena in the last hours of the round."""
    now = now or timezone.now()
    inputs = hunt.job_inputs(_job(game_account))
    chosen = hunt.options(inputs)
    if not chosen["prize_athena"]:
        return False
    listed = _listed(game_account, now)
    if not listed:
        return False
    starts = listed[0].round_ends - timedelta(hours=chosen["prize_hours"])
    athena = athena_of(_cities(game_account)[0])
    return bool(athena) and now < starts < now + athena["again"]


# ── the last hours ─────────────────────────────────────────────────────────────────────────────────────────────────

def tick(now=None) -> None:
    """Called by the service cycle: each account with the choice on, in the last hours of the round and after its end."""
    if now is None and not cache.add("piracy:prize", 1, LIST_EVERY):
        return
    from apps.jobs.models import Job
    from apps.jobs.services.eligibility import enabled_game_accounts

    now = now or timezone.now()
    jobs = {}
    for job in (Job._base_manager.filter(enabled_game_accounts("game_account__"), action_code=17, status__in=("queued", "running", "scheduled"))
                .select_related("game_account__account__organization", "game_account__account__node").order_by("created_at")):
        jobs[job.game_account_id] = job
    for job in jobs.values():
        inputs = hunt.job_inputs(job)
        chosen = hunt.options(inputs)
        try:
            if not chosen["prize_athena"]:
                _expected(job.game_account, chosen, hunt._number(inputs.get("last_capture_points")), now)
                continue
            _last_hours(job.game_account, chosen, hunt._number(inputs.get("last_capture_points")), now)
        except Exception:  # noqa: BLE001 — one account never stops the others
            logger.exception("Prize of the round failed for %s", job.game_account_id)
    for row in PiracyPrize._base_manager.filter(closed_at__isnull=True, round_ends__lt=now - PAID_FROM).select_related("game_account__account"):
        try:
            _result(row, now)
        except Exception:  # noqa: BLE001
            logger.exception("Result of the round failed for %s", row.game_account_id)


def _round_ends(game_account, now):
    return (PiracyRank._base_manager.filter(organization=game_account.account.organization, server_id=game_account.server_id, round_ends__gt=now)
            .order_by("-list_at").values_list("round_ends", flat=True).first())


def _expected(game_account, chosen: dict, points: int, now) -> None:
    """N-476: without the Athena of the last hours nothing is asked or told, but what the round brings is recorded too."""
    ends = _round_ends(game_account, now)
    found = forecast(game_account, points, now) if ends and now >= ends - timedelta(hours=chosen["prize_hours"]) else None
    if found:
        PiracyPrize._base_manager.update_or_create(game_account=game_account, round_ends=ends, defaults={
            "place": found["place"], "points": points, "expected": {t["id"]: t["each"] for t in found["cities"]}})


def _last_hours(game_account, chosen: dict, points: int, now) -> None:
    ends = _round_ends(game_account, now)
    if not ends:
        return
    row, _ = PiracyPrize._base_manager.get_or_create(game_account=game_account, round_ends=ends)
    _ambrosia(row, _cities(game_account)[1].get("ambrosia"))
    if row.told_at or now < ends - timedelta(hours=chosen["prize_hours"]):
        return
    found = forecast(game_account, points, now)
    if found is None:                                      # out of the 50: looked at again until the end
        return
    if not _athena(row, found["athena"], now):
        return
    found["ambrosia_gained"], found["ambrosia_since"] = row.ambrosia_gained, row.created_at
    if PiracyPrize._base_manager.filter(pk=row.pk, told_at__isnull=True).update(
            told_at=now, place=found["place"], points=points, expected={t["id"]: t["each"] for t in found["cities"]}):
        _tell(game_account, found, row, now)


def _ambrosia(row, value) -> None:
    """How much came in since the round is followed; what was spent does not take from it."""
    if value is None:
        return
    value = _int(value)
    if row.ambrosia is not None and value == row.ambrosia:
        return
    row.ambrosia_gained += max(0, value - row.ambrosia) if row.ambrosia is not None else 0
    row.ambrosia = value
    row.save(update_fields=["ambrosia", "ambrosia_gained", "updated_at"])


def _athena(row, athena: dict | None, now) -> bool:
    """Asks for the miracle, once, and says whether there is nothing more to wait for before the notice."""
    from apps.game.services.miracle_rules import activate
    from apps.jobs.models import Job

    if row.athena == PiracyPrize.NONE:
        row.athena, row.asked_at = (PiracyPrize.MISSING if athena is None else PiracyPrize.BUSY if not athena["ready"] else PiracyPrize.ASKED), now
        if row.athena == PiracyPrize.ASKED:
            activate(row.game_account, athena["city_id"], reason="prêmio da rodada de pirataria", trigger="piracy_prize")
            asked = Job._base_manager.filter(game_account=row.game_account, action_code=11).order_by("-created_at")[:5]
            row.job_id = next((j.pk for j in asked if str(hunt.job_inputs(j).get("city")) == athena["city_id"]), None)
        row.save(update_fields=["athena", "asked_at", "job_id", "updated_at"])
    if row.athena != PiracyPrize.ASKED:
        return True
    job = Job._base_manager.filter(pk=row.job_id).first() if row.job_id else None
    if job is not None and job.status in ("finished", "failed", "cancelled"):
        row.athena = PiracyPrize.ACTIVE if job.status == "finished" else PiracyPrize.FAILED
        row.save(update_fields=["athena", "updated_at"])
        return True
    return now - row.asked_at >= WAIT_ATHENA


# ── what the player reads ──────────────────────────────────────────────────────────────────────────────────────────

def num(value) -> str:
    return f"{int(value):,}".replace(",", ".")


def short(value) -> str:
    value = int(value)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}".replace(".", ",") + " mi"
    return f"{round(value / 1000)} mil" if value >= 1000 else str(value)


def _table(found: dict) -> str:
    # the prize is the same for the five resources: it is in the text, and a phone shows the table whole
    lines = [f"{'':<8}{'Tem':>11}{'Fica':>12}"]
    lines += [f"{row['name']:<8}{num(row['have']):>11}{num(row['after']):>12}" for row in found["rows"]]
    lines.append(f"{'Total':<8}{num(found['have']):>11}{num(found['after']):>12}")
    lines += ["", "De cada recurso, por cidade"]
    lines += [f"{city['name'][:20]:<21}{num(city['each']):>10}" for city in found["cities"]]
    return "\n".join(lines)


def _tell(game_account, found: dict, row, now) -> None:
    from apps.telegram.services.notifications import notify

    left = found["ends"] - now
    hours = max(1, round(left.total_seconds() / 3600))
    place = f"{found['place']}º lugar"
    if found["listed"] and found["reached"] and found["reached"] != found["listed"]:
        place += f" na lista, {found['reached']}º{' ou melhor' if found['maybe_better'] else ''} com os pontos de agora"
    body = [f"{place} · {num(found['points'])} pontos",
            f"A rodada acaba às {timezone.localtime(found['ends']):%H:%M}, em {hours} h",
            f"Cada cidade recebe {found['percent']}% do que o armazém protege",
            f"Prêmio: +{num(found['rows'][0]['prize'])} de cada recurso, {num(found['total'])} no total"]
    after = [f"Não cabe: {num(found['lost'])}" if found["lost"] else "Cabe tudo nos armazéns"]
    if found["colonies"]:
        cost = found["cost"]
        after += [f"Gasto: {found['colonies']} colônia{'s' if found['colonies'] > 1 else ''} · {num(cost['wood'])} de madeira, {num(cost['marble'])} de mármore e {num(cost['gold'])} de ouro",
                  f"Lucro: {num(found['profit'])} em recursos"]
    else:
        after.append(f"Gasto com colônias: nenhum · Lucro: {num(found['profit'])}")
    more = f"; se ela contar, o prêmio vai a {short(found['with_athena'])}" if found["with_athena"] else ""
    after.append({PiracyPrize.ACTIVE: f"Atena ativada em {(found['athena'] or {}).get('city_name', '')}{more}", PiracyPrize.ASKED: f"Atena pedida{more}",
                  PiracyPrize.BUSY: "Atena ainda regenerando", PiracyPrize.FAILED: "Atena não pôde ser ativada"}.get(row.athena, "Sem Templo de Atena"))
    if found["ambrosia"] is not None:
        after.append(f"Ambrosia: tem {num(found['ambrosia'])} · ganhou {num(found['ambrosia_gained'])} desde {timezone.localtime(found['ambrosia_since']):%d/%m}")
    notify("piracy_cycle", game_account=game_account, account=game_account.account,
           title=f"Prêmio da pirataria: ~{short(found['total'])} em recursos", body="\n".join(body), table=_table(found), after="\n".join(after))


def received(game_account, ends, expected: dict) -> dict:
    """{city: (of each resource, whether it is exact)}: between two readings after the end, the five resources rise
    together; what rises the same in two of them is the prize, the others also had production and transports."""
    from apps.game.models import AccountSnapshotHistory

    out, before = {}, {}
    readings = AccountSnapshotHistory._base_manager.filter(game_account=game_account, captured_at__gte=ends - timedelta(hours=1),
                                                           captured_at__lte=ends + PAID_UNTIL).order_by("captured_at").values_list("captured_at", "cities")
    for at, cities in readings:
        for city in cities if isinstance(cities, list) else []:
            key = str(city.get("id"))
            values = [_int(city.get(k)) for k, _name in RESOURCES]
            rise = [a - b for a, b in zip(values, before.get(key, values))]
            before[key] = values
            least = 0.4 * expected.get(key, 0)
            if at < ends or key in out or key not in expected or sum(r >= least for r in rise) < 4:
                continue
            same, count = Counter(r for r in rise if r >= least).most_common(1)[0]
            out[key] = (same, True) if count > 1 else (sorted(rise)[2], False)
    return out


def _result(row, now) -> None:
    """Once every city was read after the prize (or it is too late for that): what came, against what was expected."""
    from apps.telegram.services.notifications import notify

    expected = {str(k): int(v) for k, v in (row.expected or {}).items()}
    got = received(row.game_account, row.round_ends, expected) if expected else {}
    if len(got) < len(expected) and now < row.round_ends + PAID_UNTIL:
        return
    if expected and not got and now < row.round_ends + GIVE_UP:
        return
    row.received, row.closed_at = {k: {"each": v, "exact": exact} for k, (v, exact) in got.items()}, now
    row.save(update_fields=["received", "closed_at", "updated_at"])
    if not got or not row.told_at:
        return
    came, hoped = sum(v for v, _ in got.values()) * len(RESOURCES), sum(expected[k] for k in got) * len(RESOURCES)
    body = f"Esperado: {num(hoped)}"
    if row.athena == PiracyPrize.ACTIVE:
        body += "\nAtena aumentou o prêmio" if came > 1.9 * hoped else "\nAtena não aumentou o prêmio"
    if len(got) < len(expected):
        body += f"\nLido em {len(got)} de {len(expected)} cidades"
    notify("piracy_cycle", game_account=row.game_account, account=row.game_account.account, title=f"Prêmio recebido: {num(came)} em recursos", body=body)


def view(game_account, inputs: dict, now=None) -> dict | None:
    """For the page of the piracy job."""
    now = now or timezone.now()
    found = forecast(game_account, hunt._number(inputs.get("last_capture_points")), now)
    if found is None:
        return None
    chosen = hunt.options(inputs)
    top = max(max(r["after"] for r in found["rows"]), 1)
    for row in found["rows"]:
        row["had_pct"], row["prize_pct"] = round(100 * row["have"] / top, 1), round(100 * (row["prize"] - row["lost"]) / top, 1)
    past = PiracyPrize._base_manager.filter(game_account=game_account, round_ends=found["ends"]).first()
    return {**found, "on": chosen["prize_athena"], "starts": found["ends"] - timedelta(hours=chosen["prize_hours"]),
            "state": past.athena if past else "", "kept": keeps_athena(game_account, now)}
