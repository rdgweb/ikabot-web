"""N-410: a general market purchase never stays without the job that follows it.

The purchase job (812) carries its order from run to run. When a run was interrupted (the agent restarted in the middle)
nothing went on: the order stayed open for ever, every new need for that resource joined it without anyone buying, and
its trip "at sea" held the account's rest. Now the order goes on in a new job, or closes when it is too old to tell.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import PublicMarketOrder, PublicMarketPurchase
from .public_buy import BUY_ACTION_CODE, finish_order

LIVE = ("queued", "running", "scheduled")
SETTLE = timedelta(minutes=10)           # a run that has just ended may still be scheduling the next one
TOO_OLD = timedelta(hours=24)            # past this the game no longer tells whether the goods came
LATE = timedelta(hours=6)                # a trip this late no longer counts as on its way
INTERRUPTED = "acompanhamento interrompido"
# keys of the agents before 0.6.19 (one trip at a time); the trips are rebuilt from the purchases
_LEGACY_TRIP_KEYS = ("purchase_monitor_mode", "trip_purchase_id", "trip_amount", "trip_seller_city_id", "purchase_started_at",
                     "purchase_expected_outbound_seconds", "purchase_expected_total_seconds", "purchase_baseline_amount",
                     "delivered")


def still_sailing(now) -> Q:
    """Purchases really on their way (used by the rest): not the ones whose arrival is long past."""
    return Q(status="traveling") & (Q(arrival_at__gt=now - LATE) | Q(arrival_at=None, bought_at__gt=now - TOO_OLD))


def _long_past(now) -> Q:
    return Q(status="traveling") & (Q(arrival_at__lt=now - TOO_OLD) | Q(arrival_at=None, bought_at__lt=now - TOO_OLD))


def _jobs(order):
    from apps.jobs.models import Job

    return Job._base_manager.filter(game_account_id=order.game_account_id, action_code=BUY_ACTION_CODE,
                                    inputs_json__contains=str(order.pk))


def _trips(order, inputs: dict) -> list[dict]:
    """The trips at sea as the runner follows them: the hub's purchases, so one made in the interrupted run counts too."""
    known = {str(t.get("purchase_id")): t for t in inputs.get("trips") or [] if isinstance(t, dict)}
    trips = []
    for p in order.purchases.model._base_manager.filter(order=order, status="traveling").order_by("bought_at"):
        total = int((p.arrival_at - p.bought_at).total_seconds()) if p.arrival_at else 0
        trips.append(known.get(str(p.pk)) or {
            "purchase_id": str(p.pk), "amount": p.amount, "seller_city_id": p.seller_city_id,
            "seller": p.seller_player or p.seller_city_name, "started_at": int(p.bought_at.timestamp()),
            "outbound": total // 2, "total": total, "baseline": 0,
        })
    return trips + [t for key, t in known.items() if key in ("", "None")]      # bought, but the hub was not told


def _give_up_old_trips(order, now) -> None:
    PublicMarketPurchase._base_manager.filter(_long_past(now), order=order).update(
        status="failed", note=f"entrega não conferida: {INTERRUPTED}", updated_at=now)


def pick_up(order, job, *, now=None):
    """Go on with an open order whose last job is `job` (ended, or being recovered now). Returns the new job, or None
    when the order was closed or has to wait (plan paused, account off)."""
    from apps.jobs.models import JobLog
    from apps.jobs.services.recovery import (_MAX_CONSECUTIVE_ORPHAN_RESUMES, _ORPHAN_RESUME_TRIGGER, _consecutive_orphan_resumes,
                                             _orphan_resume_delay_seconds, _parse_inputs)
    from apps.jobs.services.workflows import create_job_with_workflow

    now = now or timezone.now()
    with transaction.atomic():
        order = PublicMarketOrder._base_manager.select_for_update().select_related("game_account__account__node").get(pk=order.pk)
        if order.status != "open" or _jobs(order).filter(status__in=LIVE).exclude(pk=job.pk if job else None).exists():
            return None
        _give_up_old_trips(order, now)
        workflow = job.workflow if job else None
        if job is None:
            finish_order(order, status="stopped", reason=INTERRUPTED)
            return None
        if (job.status == "cancelled" and job.exit_code != 98) or (workflow and workflow.status == "cancelled"):
            finish_order(order, status="cancelled", reason="o job da compra foi cancelado")
            return None
        inputs = _parse_inputs(job.inputs_json)
        trips = _trips(order, inputs)
        ended = job.finished_at or now
        if (ended < now - TOO_OLD and not trips) or _consecutive_orphan_resumes(job) >= _MAX_CONSECUTIVE_ORPHAN_RESUMES:
            finish_order(order, status="stopped", reason=INTERRUPTED)          # the plan asks again for what it still lacks
            return None
        if (workflow and workflow.status == "paused") or not order.game_account.active:
            return None
        ga = order.game_account
        inputs = {k: v for k, v in inputs.items() if k not in _LEGACY_TRIP_KEYS and k != "__pending_patch"}
        following = create_job_with_workflow(
            account=ga.account, game_account=ga, node=ga.account.node, profile=job.profile, action_code=BUY_ACTION_CODE,
            inputs={**inputs, "trips": trips}, timeout_sec=job.timeout_sec, source_job=job, status="scheduled",
            scheduled_for=now + timedelta(seconds=_orphan_resume_delay_seconds()), start_new_run=True,
            trigger_type=_ORPHAN_RESUME_TRIGGER,
        )
        order.job = following
        order.save(update_fields=["job", "updated_at"])
        JobLog.objects.create(job=following, level="info",
                              message=f"Compra retomada: o job anterior {job.pk} foi interrompido"
                                      + (f"; {len(trips)} viagem(ns) no mar" if trips else "") + ".")
        return following


def order_of(job):
    from apps.jobs.services.recovery import _parse_inputs

    order_id = _parse_inputs(job.inputs_json).get("public_order_id")
    return PublicMarketOrder._base_manager.filter(pk=order_id).first() if order_id else None


def sweep(node, *, now=None) -> int:
    """Orders of this agent's accounts left without a job, however it ended; called with the recovery of its jobs."""
    now = now or timezone.now()
    handled = 0
    for order in PublicMarketOrder._base_manager.filter(status="open", game_account__account__node=node,
                                                        created_at__lt=now - SETTLE):
        jobs = _jobs(order)
        if jobs.filter(status__in=LIVE).exists():
            continue
        # sorted here: with ORDER BY ... LIMIT 1 the database walks the whole job table
        newest = max(jobs.values_list("created_at", "pk"), default=None)
        last = jobs.model._base_manager.select_related("workflow", "workflow_run", "profile").get(pk=newest[1]) if newest else None
        if last is not None and last.finished_at and last.finished_at > now - SETTLE:
            continue
        pick_up(order, last, now=now)
        handled += 1
    for order in PublicMarketOrder._base_manager.filter(
            pk__in=PublicMarketPurchase._base_manager.filter(_long_past(now), order__game_account__account__node=node)
            .exclude(order__status="open").values("order_id")):
        if not _jobs(order).filter(status__in=LIVE).exists():
            _give_up_old_trips(order, now)
            handled += 1
    return handled
