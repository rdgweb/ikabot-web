"""N-378: the merchant ships of a character split between the raids it has going.

Each raid (one per target, as a raid lives on as a chain of rescheduled jobs) gets an equal part of the fleet; by default 10% stay
out of the raids even with freighters, as small routes require merchants. The agent asks this for
each trip and the Movimentos tab shows it, so both read the same numbers.
"""
from __future__ import annotations

import json
import time

RAID_ACTION_CODE = 1008
DEFAULT_PERCENT = 10
COLONY_HOLD = 2 * 3600        # N-443: the ships kept for a colony are let go when its job stops asking for them
COLONY_RETRY = 10 * 60
ACTIVE = ("queued", "running", "scheduled")


def _inputs(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def active_raids(game_account_ids) -> dict[str, list[dict]]:
    """{game account id: [{"target", "job_id", "ships_out"}]}, one entry per target being raided."""
    from apps.jobs.models import Job

    out: dict[str, dict[str, dict]] = {}
    rows = (Job.objects.filter(game_account_id__in=list(game_account_ids), action_code=RAID_ACTION_CODE,
                                     status__in=ACTIVE)
            .order_by("created_at").values_list("pk", "game_account_id", "inputs_json",
                                                "game_account__raidfleetpolicy__distribution_percent",
                                                "game_account__raidfleetpolicy__departure_percent"))
    for pk, ga_id, raw, percent, departure in rows:
        inputs = _inputs(raw)
        target = str(inputs.get("target_city_id") or pk)
        phase = str(inputs.get("_phase") or "send")
        if phase == "send" and (inputs.get("raid_paused") or inputs.get("raid_skip")):
            continue
        out.setdefault(str(ga_id), {})[target] = {
            "target": target, "job_id": str(pk), "phase": phase, "percent": percent,
            "departure": departure or 90,
            # the ships of a trip are away from the send until the loot is home
            "ships_out": int(inputs.get("_transporters_sent") or 0) if phase in ("check_battle", "wait_movements") else 0,
        }
    return {ga: list(by_target.values()) for ga, by_target in out.items()}


def colony_ships(game_account_ids) -> dict[str, int]:
    """N-443: {game account id: merchant ships that a colony of the special cycle is waiting for}. N-470: to leave, or for
    the goods of its next levels."""
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone
    from apps.piracy.models import PiracyColony

    asked = timezone.now() - timedelta(seconds=COLONY_HOLD)
    rows = PiracyColony._base_manager.filter(Q(status=PiracyColony.WAITING, moved_at__gt=asked) | Q(status=PiracyColony.BUILDING, updated_at__gt=asked),
                                             game_account_id__in=list(game_account_ids), ships__gt=0)
    out = {}
    for ga, ships in rows.values_list("game_account_id", "ships"):
        out[str(ga)] = out.get(str(ga), 0) + ships
    return out


def fleet_movements(movements):
    """Count own merchant transports and locate raids still at sea. Never count expired or foreign trips."""
    now = time.time()
    transports, away, seen = 0, set(), set()
    for m in (movements or {}).get("movement_details") or []:
        if not isinstance(m, dict) or m.get("is_own") is not True:
            continue
        try:
            if not float(m.get("event_time") or 0) > now:
                continue
        except (ValueError, TypeError):
            continue
        if m.get("mission") == "transport":
            fleet = m.get("fleet")
            count = fleet.get("transport") if isinstance(fleet, dict) else None
            key = str(m.get("event_id") or "")
            if key and key not in seen and str(count).isdecimal():
                seen.add(key)
                transports += int(count)
        elif m.get("mission") == "plunder":
            for side in ("origin", "target"):
                city = m.get(side)
                if isinstance(city, dict):
                    away.add(str(city.get("cityId") or city.get("id") or ""))
    return transports, away


def ship_plan(base: dict, raids: list[dict], extra_target: str = "", *, movements=None, colony: int = 0) -> dict:
    """The split for one character: total, reserve (for the loot's shipping), share (per raid), raids. N-443: the ships that a
    colony waits for come out first; a fleet smaller than that never keeps any for it."""
    base = base or {}
    raids = list(raids or [])
    if extra_target and extra_target not in {r["target"] for r in raids}:
        raids.append({"target": extra_target, "job_id": "", "phase": "send", "ships_out": 0})
    total = int(base.get("max_transporters") or 0)
    has_freighter = int(base.get("free_freighters") or 0) > 0
    percent = raids[0].get("percent") if raids else None
    if percent is None:
        percent = DEFAULT_PERCENT
    colony = colony if 0 < colony <= total else 0
    reserve = ((total - colony) * percent + 99) // 100 if raids else 0
    share = (total - colony - reserve) // len(raids) if raids else 0
    transports, away = fleet_movements(movements)
    # The job can be several minutes behind the actual return. Restore the quota
    # before the next distribution, even while the raid is still waiting.
    raids = [dict(r, ships_out=0) if r.get("phase") == "wait_movements" and r["target"] not in away else r
             for r in raids]
    return {"total": total, "reserve": reserve, "share": share, "raids": raids, "freighter": has_freighter,
            "colony": colony, "distribution_percent": percent, "transporting": transports,
            "departure_percent": raids[0].get("departure", 90) if raids else 90,
            "free": int(base.get("free_transporters") or 0)}


def target_names(server_id: str, targets) -> dict[str, str]:
    """{city id: "City (owner)"} from the newest world reading."""
    from apps.worldintel.models import WorldDumpCity

    names: dict[str, str] = {}
    ids = [t for t in targets if str(t).isdigit()]
    if not ids:
        return names
    for cid, name, owner in (WorldDumpCity._base_manager.filter(game_city_id__in=ids, dump__game_account__server_id=server_id)
                             .order_by("dump__captured_at").values_list("game_city_id", "name", "owner_name")):
        names[str(cid)] = f"{name} ({owner})" if owner else str(name)
    return names


def held_ships(game_account_id: str, exclude_job_id: str = "") -> dict:
    """The merchant ships in port that belong to a raid's part (its part less what it has at sea): no other job may
    load them. The asking raid's own part is left out of it. {"held": n, "share", "reserve", "raids", "colony"}; held
    includes the ships kept for a colony."""
    from apps.game.models import AccountSnapshot
    from apps.jobs.models import Job

    ga_id = str(game_account_id or "")
    raids = active_raids([ga_id]).get(ga_id, []) if ga_id else []
    colony = colony_ships([ga_id]).get(ga_id, 0) if ga_id else 0
    if not raids and not colony:
        return {"held": 0, "share": 0, "reserve": 0, "raids": 0, "colony": 0}
    snap = AccountSnapshot.objects.filter(game_account_id=ga_id).only("base_snapshot", "movements").first()
    plan = ship_plan((snap.base_snapshot if snap else {}) or {}, raids, movements=snap.movements if snap else None, colony=colony)
    own_target = ""
    if exclude_job_id:
        job = Job.objects.filter(pk=exclude_job_id, game_account_id=ga_id).only("inputs_json").first()
        own_target = str(_inputs(job.inputs_json).get("target_city_id") or "") if job else ""
    held = sum(max(0, plan["share"] - r["ships_out"]) for r in plan["raids"] if r["target"] != own_target)
    return {"held": held + plan["colony"], "colony": plan["colony"], "share": plan["share"], "reserve": plan["reserve"], "raids": len(plan["raids"]),
            "total": plan["total"], "transporting": plan["transporting"]}


def recheck_waiting_colony(ga_id, free):
    """N-443: a fresh reading shows the ships that a colony waits for: the piracy job founds it now, not at its next turn."""
    from datetime import timedelta

    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone
    from apps.jobs.models import Job, JobLog
    from apps.piracy.models import PiracyColony

    now = timezone.now()
    before = now - timedelta(seconds=COLONY_RETRY)
    colony = PiracyColony._base_manager.filter(Q(status=PiracyColony.WAITING, moved_at__lt=before) | Q(status=PiracyColony.BUILDING, updated_at__lt=before),
                                               game_account_id=ga_id, ships__gt=0, next_at__gt=now).first()
    if type(free) is not int or colony is None:
        return
    held = held_ships(ga_id)
    if free - (held["held"] - held["colony"]) < colony.ships:
        return
    with transaction.atomic():
        PiracyColony._base_manager.filter(pk=colony.pk).update(next_at=now)
        job = Job.objects.filter(game_account_id=ga_id, action_code=17, status="scheduled", scheduled_for__gt=now + timedelta(minutes=1)
                                 ).exclude(workflow__status__in=["paused", "cancelled"]).first()
        if job and Job.objects.filter(pk=job.pk, status="scheduled", scheduled_for=job.scheduled_for).update(scheduled_for=now, updated_at=now):
            JobLog.objects.create(job=job, level="info", message=f"{free} mercantes livres: " + (
                "a colônia que esperava barcos sai agora." if colony.status == PiracyColony.WAITING else "os recursos da colônia saem agora."))


def recheck_waiting_raids(ga_id, free):
    """A fresh full reading may bring forward a ship retry, never a different wait or a paused raid."""
    from django.db import transaction
    from django.utils import timezone
    from apps.jobs.models import Job, JobLog
    from apps.jobs.services.workflows import reconcile_workflow_for_job

    if type(free) is not int or free <= 0:
        return
    now = timezone.now()
    waiting = Job.objects.filter(game_account_id=ga_id, action_code=RAID_ACTION_CODE, status="scheduled",
                                 scheduled_for__gt=now).exclude(workflow__status__in=["paused", "cancelled"])
    for job in waiting:
        inputs = _inputs(job.inputs_json)
        retry = inputs.get("_ships_retry")
        if not isinstance(retry, dict) or inputs.get("_phase") != "send" or inputs.get("raid_paused") or inputs.get("raid_skip"):
            continue
        if retry.get("source") != str(job.source_job_id) or not all(
                type(retry.get(k)) is int for k in ("free", "minimum", "held")):
            continue
        if free <= retry["free"] or free < retry["minimum"] + retry["held"]:
            continue
        with transaction.atomic():
            changed = Job.objects.filter(pk=job.pk, status="scheduled", scheduled_for=job.scheduled_for,
                                         inputs_json=job.inputs_json).update(scheduled_for=now, updated_at=now)
            if changed:
                JobLog.objects.create(job=job, level="info", message=f"[Raid] Nova leitura com {free} mercantes livres. Antecipando conferência no jogo.")
                reconcile_workflow_for_job(job)
