"""History retention never stops work. Only a manual archive cancels jobs."""
import json
import logging
from threading import Thread
from uuid import UUID

from django.core.cache import cache
from django.db import connections, transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from ..models import ConstructionResourceReservation, Job, Workflow, WorkflowRun

LIVE = ("queued", "scheduled", "running")
CLOSED = ("finished", "cancelled", "problem")


def inactive(workflows):
    return workflows.filter(status__in=("finished", "cancelled")).filter(
        ~Exists(Job.objects.filter(workflow_id=OuterRef("pk"), status__in=LIVE)),
        ~Exists(WorkflowRun.objects.filter(workflow_id=OuterRef("pk")).exclude(status__in=CLOSED)),
    )


@transaction.atomic
def prune_history(workflow_id, limit):
    """Keep the latest N closed runs in addition to all live runs and their roots."""
    wf = Workflow.objects.select_for_update().get(pk=workflow_id)
    jobs = Job.objects.filter(workflow=wf)
    live = jobs.filter(status__in=LIVE)
    roots = set(live.exclude(root_job_id=None).values_list("root_job_id", flat=True))
    if wf.root_job_id and (roots or wf.status not in CLOSED or live.exists()):
        roots.add(wf.root_job_id)
    protected = jobs.filter(Q(status__in=LIVE) | Q(pk__in=roots))
    runs = WorkflowRun.objects.filter(workflow=wf, archived_at=None, status__in=CLOSED).filter(
        ~Exists(protected.filter(workflow_run_id=OuterRef("pk"))))
    ids = list(runs.order_by("-sequence").values_list("pk", flat=True)[limit:limit+500])
    if not ids:
        return 0
    stamp = timezone.now()
    jobs.filter(workflow_run_id__in=ids, archived_at=None).exclude(status__in=LIVE).update(archived_at=stamp)
    return WorkflowRun.objects.filter(pk__in=ids, archived_at=None).update(archived_at=stamp)


def _cleanup(org):
    from apps.orgs.scope import activate, deactivate
    from apps.settings_app.utils import get_int_setting
    token = activate(org)
    try:
        limit = max(1, get_int_setting("workflow_max_runs_per_workflow", 150))
        candidates = WorkflowRun.objects.filter(
            workflow__account__organization=org, archived_at=None, status__in=CLOSED
        ).values("workflow_id").annotate(total=Count("pk")).filter(total__gt=limit)
        for row in candidates.order_by("-total"):
            prune_history(row["workflow_id"], limit)
    except Exception:
        logging.getLogger(__name__).exception("Workflow history cleanup failed")
    finally:
        deactivate(token)
        connections.close_all()


def schedule_cleanup(org):
    if org and cache.add(f"jobs:history:{org.pk}", 1, timeout=900):
        Thread(target=_cleanup, args=(org,), daemon=True).start()


def _reserved_ids(job):
    try:
        for item in json.loads(job.inputs_json).get("raid_queue") or []:
            if item.get("workflow"):
                yield UUID(str(item["workflow"]))
    except (ValueError, TypeError, AttributeError):
        return


@transaction.atomic
def manual_archive(workflows):
    now = timezone.now()
    # Only the explicit workflow and its not-yet-started raid reservations belong to this operation.
    selected = list(workflows.filter(archived_at=None).select_for_update().order_by("pk"))
    ids = [wf.pk for wf in selected]
    jobs = Job.objects.filter(workflow_id__in=ids)
    live = jobs.filter(status__in=LIVE)
    for job in live.filter(action_code=1008):
        Workflow.objects.filter(pk__in=list(_reserved_ids(job)), game_account_id=job.game_account_id,
                                account_id=job.account_id, root_job_id=None, status="waiting").update(
            status="cancelled", archived_at=now, finished_at=now, updated_at=now)
    # Archiving one reserved destination should not strand the rest of the active queue.
    pending = {str(wf.pk) for wf in selected if not wf.root_job_id and wf.status == "waiting"}
    if pending:
        heads = Job.objects.select_for_update().filter(
            game_account_id__in=[wf.game_account_id for wf in selected if str(wf.pk) in pending],
            action_code=1008, status__in=LIVE, inputs_json__contains="raid_queue").exclude(workflow_id__in=ids)
        for head in heads:
            data = json.loads(head.inputs_json)
            queue = data.get("raid_queue") or []
            keep = [item for item in queue if item.get("workflow") not in pending]
            if len(keep) != len(queue):
                data["raid_queue"] = keep
                Job.objects.filter(pk=head.pk).update(inputs_json=json.dumps(data))
    running = set(live.values_list("workflow_id", flat=True))
    live.update(status="cancelled", finished_at=now, updated_at=now, lease_expires_at=None)
    ConstructionResourceReservation.objects.filter(job__in=jobs, status="active").update(status="cancelled")
    WorkflowRun.objects.filter(workflow_id__in=ids).exclude(status__in=CLOSED).update(
        status="cancelled", finished_at=now, updated_at=now)
    qs = Workflow.objects.filter(pk__in=ids)
    qs.filter(Q(pk__in=running) | ~Q(status__in=CLOSED)).update(
        status="cancelled", finished_at=now, paused_at=None, active_run=None)
    return qs.update(archived_at=now, updated_at=now, next_scheduled_for=None)
