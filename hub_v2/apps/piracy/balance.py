"""N-476: whether the piracy of a round was worth it: what was spent on colonies against what the round gives, for each
account and for all of them. Resources and gold are never added together."""
from __future__ import annotations

from django.utils import timezone
from django.utils.dateparse import parse_date

from . import hunt, prize
from .models import PiracyColony, PiracyPrize, PiracyRaid

ROUNDS = 6
SUMS = ("prize", "wood", "marble", "gold_out", "gold_in", "missions", "colonies", "won", "back", "points", "net", "gold")


def balance(organization, server_id: str, ends, chosen: str = "", now=None) -> dict | None:
    """`ends`: when the round that the page shows ends; `chosen`: the day of another round that was asked for."""
    now = now or timezone.now()
    accounts = hunt._accounts(organization, server_id)
    rows = PiracyPrize._base_manager.filter(game_account__in=accounts)
    rounds = sorted({*rows.values_list("round_ends", flat=True), *([ends] if ends else [])}, reverse=True)[:ROUNDS]
    day = parse_date(chosen) if chosen else None
    shown = next((r for r in rounds if timezone.localtime(r).date() == day), ends or (rounds[0] if rounds else None))
    if not shown:
        return None
    start, over = hunt._round_start(shown), shown <= now
    jobs = {} if over else hunt.jobs_of(organization, server_id)
    kept = {r.game_account_id: r for r in rows.filter(round_ends=shown)}
    colonies, raids = {}, {}
    for colony in (PiracyColony._base_manager.filter(game_account__in=accounts, created_at__gte=start, created_at__lt=shown)
                   .exclude(status__in=prize.NOT_FOUNDED)):
        colonies.setdefault(colony.game_account_id, []).append(colony)
    for raid in PiracyRaid._base_manager.filter(game_account__in=accounts, sent_at__gte=start, sent_at__lt=shown, status__in=(PiracyRaid.WON, PiracyRaid.LOST)):
        raids.setdefault(raid.game_account_id, []).append(raid)
    items = [_account(ga, jobs.get(ga.pk), kept.get(ga.pk), colonies.get(ga.pk, []), raids.get(ga.pk, []), over, now) for ga in accounts]
    items = sorted((i for i in items if i["prize"] or i["colonies"] or i["back"]), key=lambda i: (-i["net"], i["name"].casefold()))
    top = max((i["prize"] for i in items), default=0)
    for item in items:
        item["width"] = round(100 * item["prize"] / top, 1) if top else 0
    return {"rounds": [{"ends": r, "on": r == shown} for r in rounds], "ends": shown, "over": over, "rows": items,
            "received": over and any(i["received"] for i in items), **{key: sum(i[key] for i in items) for key in SUMS}}


def _account(ga, job, row, colonies, raids, over: bool, now) -> dict:
    found = prize.forecast(ga, hunt._number(job[1].get("last_capture_points")), now) if job else None
    each = prize.RESOURCES
    came = {k: hunt._number(v.get("each")) for k, v in ((row.received if row else None) or {}).items() if isinstance(v, dict)}
    if came:
        value = sum(came.values()) * len(each)
    elif over:
        value = sum(hunt._number(v) for v in (row.expected or {}).values()) * len(each) if row else 0
    else:
        value = found["total"] - found["lost"] if found else 0       # what does not fit in the warehouses is not received
    cost, missions = prize.colony_cost(colonies), (row.missions if row else None) or {}
    earned = hunt._number(missions.get("gold"))
    return {"name": ga.name, "place": found["place"] if found else row.place if row else 0, "prize": value, "received": bool(came),
            "wood": cost["wood"], "marble": cost["marble"], "gold_out": cost["gold"], "gold_in": earned, "gold": earned - cost["gold"],
            "missions": hunt._number(missions.get("count")), "colonies": len(colonies), "back": len(raids),
            "won": sum(1 for r in raids if r.status == PiracyRaid.WON), "points": sum(max(0, r.gained or 0) for r in raids),
            "net": value - cost["wood"] - cost["marble"]}
