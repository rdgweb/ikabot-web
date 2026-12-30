"""Dispatch jobs to Celery workers bound to a specific node queue."""

from __future__ import annotations

import ast
import json
from datetime import datetime

from apps.jobs.models import Job
from config.celery import app as celery_app

TASK_NAME = "agent_v2.execute_job"


def _serialize_inputs(job: Job) -> dict:
    try:
        return json.loads(job.inputs_json) if job.inputs_json else {}
    except (json.JSONDecodeError, TypeError):
        try:
            parsed = ast.literal_eval(job.inputs_json or "{}")
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}


def _serialize_progress(job: Job) -> dict:
    raw = job.progress_json
    if not raw:
        return {}
    try:
        return json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else {})
    except Exception:
        try:
            parsed = ast.literal_eval(raw)       # N-152: inboxes saved as the dict's repr before the fix
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}


# N-141: shipments that may ask Poseidon or Hermes when they take most of the account's cargo ships
MIRACLE_SHIPMENT_ACTIONS = frozenset({2, 3})


def _miracle_rules(job: Job) -> dict:
    from apps.accounts.models import Account
    from apps.game.services.miracle_rules import agent_rules

    organization = Account._base_manager.filter(pk=job.account_id).select_related("organization").first()
    rules = agent_rules(getattr(organization, "organization", None))
    if job.action_code == 1008:
        return {key: rules[key] for key in ("troop_miracles", "fleet_miracles")}
    raid_miracles = {*rules.pop("troop_miracles"), *rules.pop("fleet_miracles")}
    if POSEIDON in raid_miracles and POSEIDON in rules["speed_miracles"] and _raid_needs_speed(job.game_account_id):
        rules["speed_miracles"] = [name for name in rules["speed_miracles"] if name != POSEIDON]
    return rules


POSEIDON = "Templo de Poseidon"
LONG_RAID_SECONDS = 30 * 60


def _raid_needs_speed(game_account_id) -> bool:
    """N-434: a shipment does not spend Poseidon while the character has a raid that sails for long. The temple takes
    from 5 h to a day to regenerate, and one crossing of the raid is worth more than a shipment. A raid next door (a few
    minutes away) gains nothing with it, so the shipment keeps it."""
    from .raid_ships import ACTIVE, _inputs

    if not game_account_id:
        return False
    for raw in Job._base_manager.filter(game_account_id=game_account_id, action_code=1008, status__in=ACTIVE
                                        ).values_list("inputs_json", flat=True):
        raid = _inputs(raw)
        if (raid.get("_phase") or "send") == "send" and (raid.get("raid_paused") or raid.get("raid_skip")):
            continue
        try:
            trip = int(float(raid.get("_travel_seconds") or 0))
        except (TypeError, ValueError):
            trip = 0
        if not trip or trip >= LONG_RAID_SECONDS:          # not sailed yet: it may be a long one
            return True
    return False


def build_payload(job: Job) -> dict:
    from .city_expansion import prepare_city_scope

    payload = {
        "job_id": str(job.pk),
        "account_id": str(job.account_id),
        "game_account_id": str(job.game_account_id) if job.game_account_id else None,
        "source_job_id": str(job.source_job_id) if job.source_job_id else None,
        "root_job_id": str(job.root_job_id) if job.root_job_id else None,
        "action_code": job.action_code,
        "inputs": prepare_city_scope(job, _serialize_inputs(job)),
        "progress": _serialize_progress(job),
        "timeout_sec": job.timeout_sec,
    }
    if job.action_code == 1008 and job.game_account_id:
        inputs = payload["inputs"]
        policy = inputs.get("raid_policy")
        if policy and (inputs.get("_phase") or "send") == "send":
            # Update the shortage decision only. Preserve the approved composition,
            # training receipts and any manual order without an automatic policy.
            from apps.combat.models import RaidPolicy
            current = RaidPolicy.objects.filter(game_account_id=job.game_account_id).values_list("shortage", flat=True).first()
            inputs["raid_policy"] = {**policy, "shortage": current or "wait"}
    if job.action_code == 1005 and payload["inputs"].get("mode") == "maintain":
        # Only coordinate training while an automatic replenishment could overlap this loop.
        from .raid_ships import ACTIVE, _inputs
        active = Job.objects.filter(game_account_id=job.game_account_id, status__in=ACTIVE)
        away = {}
        tracking = False
        for raw in active.filter(action_code=1008).values_list("inputs_json", flat=True):
            raid = _inputs(raw)
            policy = raid.get("raid_policy")
            if not policy or raid.get("_phase") != "check_battle":
                continue
            tracking |= policy.get("replenish") == "all"
            # Troops out fighting have not yet been confirmed lost. Never move them as surplus.
            sent = away.setdefault(str(raid.get("_source_city_id")), {})
            for uid, n in raid.get("units", {}).items():
                sent[uid] = sent.get(uid, 0) + int(n)
        from apps.combat.models import RaidTraining
        from django.utils import timezone
        returning = RaidTraining.objects.filter(game_account_id=job.game_account_id, returning_until__gt=timezone.now())
        for cities, survivors in returning.values_list("cities", "survivors"):
            sent = away.setdefault(cities[0], {})
            for uid, n in survivors.items():
                sent[uid] = sent.get(uid, 0) + int(n)
        payload["raid_away"] = away
        payload["track_raid_training"] = tracking or active.filter(
            action_code=1005, inputs_json__contains='"raid_replacement"').exists()
    if job.action_code in MIRACLE_SHIPMENT_ACTIONS or job.action_code == 1008:
        try:
            payload["miracle_rules"] = _miracle_rules(job)
        except Exception:  # noqa: BLE001 - the job runs without the rule rather than not at all
            payload["miracle_rules"] = {}
    return payload


def dispatch_job(job: Job, eta: datetime | None = None) -> None:
    from apps.accounts.models import Node
    from .eligibility import enabled_jobs

    if not Job._base_manager.filter(pk=job.pk).filter(enabled_jobs()).exists():
        return

    node = Node._base_manager.select_related("organization").filter(pk=job.node_id).first()
    from core.auth.agent_policy import operation_state
    if node is None or not operation_state(node)["operation_allowed"]:
        return  # queued work is preserved; never send it to the broker while blocked
    transport = node.transport
    if transport == Node.TRANSPORT_HTTPS:
        # N-106 3b-2: the job stays in the database and the node's agent claims it over HTTPS
        # when it is due; nothing goes to the broker.
        if eta is not None:
            Job._base_manager.filter(pk=job.pk).update(scheduled_for=eta)
        return
    celery_app.send_task(
        TASK_NAME,
        kwargs={"job": build_payload(job)},
        queue=str(job.node_id),
        eta=eta,
    )
