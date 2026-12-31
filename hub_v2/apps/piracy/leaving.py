"""N-450: a temporary colony that the special cycle no longer needs is abandoned by the job "Abandonar Colônia" (821)."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import hunt
from .models import PiracyColony

ACTION = 821
WAITING = ("queued", "running", "scheduled")
AGAIN = timedelta(minutes=10)                        # a job that ended without abandoning is not followed by another at once


def hand_over(game_account, out: dict) -> dict:
    """The orders to abandon become jobs; the piracy job only looks whether the town is gone, and never waits there."""
    for order in out.get("orders") or []:
        if order["do"] == "abandon":
            order["do"] = "leave"
            _job(game_account, order)
    return out


def _of_town(game_account, town_id: str) -> list:
    from apps.jobs.models import Job

    return [j for j in Job._base_manager.filter(game_account=game_account, action_code=ACTION, created_at__gt=timezone.now() - timedelta(days=3))
            if str(hunt.job_inputs(j).get("city_id") or "") == town_id]


@transaction.atomic
def _job(game_account, order: dict):
    from apps.accounts.models import GameAccount
    from apps.jobs.services.workflows import create_job_with_workflow

    town, known = str(order.get("town_id") or ""), [str(t) for t in order.get("known_towns") or []]
    if not town or not known or town in known:
        return None
    GameAccount._base_manager.select_for_update().get(pk=game_account.pk)
    if any(j.status in WAITING or j.created_at > timezone.now() - AGAIN for j in _of_town(game_account, town)):
        return None
    colony = PiracyColony._base_manager.get(pk=order["colony_id"])
    account = game_account.account
    return create_job_with_workflow(
        account=account, game_account=game_account, node=account.node, action_code=ACTION, status="queued", trigger_type="piracy_cycle",
        inputs={"city_id": town, "city_name": f"Polis [{colony.x}:{colony.y}]", "piracy_colony": str(colony.pk), "island_id": colony.island_id,
                "position": colony.position, "known_towns": known})


def town_gone(game_account, told: dict) -> dict:
    """The job saw that the town is no longer in the account: the slot is free and the next colony may leave now."""
    town = str(told.get("town_id") or "")
    colony = PiracyColony._base_manager.filter(game_account=game_account, town_id=town, status__in=PiracyColony.OPEN).first() if town else None
    if told.get("what") != "gone" or colony is None:
        return {"ok": False}
    out = hunt.report(game_account, {"what": "gone", "colony_id": str(colony.pk)})
    if out.get("ok"):
        _piracy_now(game_account)
    return out


def _piracy_now(game_account) -> None:
    from apps.jobs.models import Job, JobLog

    now = timezone.now()
    job = (Job._base_manager.filter(game_account=game_account, action_code=17, status="scheduled",
                                    scheduled_for__gt=now + timedelta(minutes=1)).exclude(workflow__status__in=["paused", "cancelled"]).first())
    if job and Job._base_manager.filter(pk=job.pk, status="scheduled", scheduled_for=job.scheduled_for).update(scheduled_for=now, updated_at=now):
        JobLog.objects.create(job=job, level="info", message="Colônia abandonada: o ciclo continua agora.")


def place_of(game_account, extra: dict) -> str:
    """'[77:75]' of the town being abandoned, from the cycle's colonies or the account's own towns."""
    from apps.game.models import AccountSnapshot

    town = str((extra or {}).get("city_id") or "")
    colony = PiracyColony._base_manager.filter(game_account=game_account, town_id=town).first() if town and game_account else None
    if colony:
        return f"[{colony.x}:{colony.y}]"
    snap = AccountSnapshot._base_manager.filter(game_account=game_account).only("cities").first() if game_account else None
    city = next((c for c in (snap.cities if snap else None) or [] if isinstance(c, dict) and str(c.get("id")) == town), None)
    return f"[{city.get('x')}:{city.get('y')}]" if city and city.get("x") else ""
