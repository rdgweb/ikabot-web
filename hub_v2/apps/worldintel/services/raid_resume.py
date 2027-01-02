"""N-473: a raid that ended in an error no longer takes its queue with it: an interrupted run goes on by itself, and a queue
that stopped stays on the page until someone resumes or closes it."""
from __future__ import annotations

import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.accounts.services.agent_versions import parse_version
from apps.jobs.models import Job, JobLog, Workflow
from apps.jobs.services.raid_ships import ACTIVE, _inputs

READS_FIRST = (0, 25, 0)                      # the agent looks for the troops in the game before sending anything
SHOWN_DAYS = 60                               # a stopped queue with targets still waiting
ALONE_DAYS = 7                                # one with nothing else waiting
LOOT_HOURS = 24                               # after this, what came home is no longer "the loot of the last trip"
AGAIN_IN = 60
REASONS = (("Execucao orfa", "O agente parou no meio"), ("Sem relatório", "Sem relatório da batalha"),
           ("Derrota", "Perdeu a batalha"), ("recusou o envio", "O jogo recusou o envio"),
           ("sessão", "Não conseguiu entrar na conta"), ("Sem tropas", "Sem tropas para enviar"),
           ("Sem cidade/tropas", "Sem tropas para enviar"), ("Plunder falhou", "O envio não saiu"))


def can_go_on(job, data) -> bool:
    """Only an agent that reads the movements first may repeat a departure: the army may already be at sea."""
    if str(data.get("_phase") or "send") in ("check_battle", "wait_movements", "recall_fleet"):
        return True
    return (parse_version(job.node.agent_version) or ()) >= READS_FIRST


def _again(job, data, *, now, seconds, trigger):
    """The same raid in a new job, from the step where it stopped."""
    from apps.jobs.services.workflows import create_job_with_workflow

    data = dict(data)
    patch = data.pop("__pending_patch", None)
    if isinstance(patch, dict):
        data.update(patch)
    if data.get("_phase") == "wait_movements" and (
            Job.objects.filter(source_job_id=job.pk, action_code=2).exists() or job.updated_at < now - timedelta(hours=LOOT_HOURS)):
        data["_shipped_trip"] = data.get("_trips_done")          # the loot has already gone on to the other cities
    new = create_job_with_workflow(
        account=job.account, game_account=job.game_account, node=job.account.node, profile=job.profile, action_code=1008,
        inputs={**data, "_recovered": 1}, timeout_sec=job.timeout_sec, source_job=job, status="scheduled",
        scheduled_for=now + timedelta(seconds=seconds), start_new_run=True, trigger_type=trigger)
    JobLog.objects.create(job=new, level="info", message="[Raid] Retomando o saque. O jogo diz onde a tropa está antes de qualquer envio.")
    return new


def after_interruption(job, *, now):
    """The agent died during a run: the raid goes on by itself. None when it cannot."""
    from apps.jobs.services.recovery import _MAX_CONSECUTIVE_ORPHAN_RESUMES, _ORPHAN_RESUME_TRIGGER, _consecutive_orphan_resumes

    data = _inputs(job.inputs_json)
    target = str(data.get("target_city_id") or "")
    if (not target or not job.game_account_id or not can_go_on(job, data) or (job.workflow and job.workflow.status in ("paused", "cancelled"))
            or _consecutive_orphan_resumes(job) >= _MAX_CONSECUTIVE_ORPHAN_RESUMES):
        return None
    if data.get("_queue_successor"):
        return Job.objects.filter(pk=data["_queue_successor"]).first()
    for other in Job.objects.filter(game_account_id=job.game_account_id, action_code=1008, status__in=ACTIVE).exclude(pk=job.pk):
        if str(_inputs(other.inputs_json).get("target_city_id")) == target:
            return other                                         # the next step had already been scheduled
    return _again(job, data, now=now, seconds=AGAIN_IN, trigger=_ORPHAN_RESUME_TRIGGER)


def head_item(data) -> dict:
    return data.get("raid_target") or {"city": str(data["target_city_id"]), "island": str(data.get("island_id") or ""),
                                       "owner": str(data.get("target_owner_id") or ""), "name": f"Cidade {data['target_city_id']}",
                                       "source": str(data.get("_source_city_id") or data.get("source_city_id") or "")}


def stopped(organization, server_id) -> list[tuple[Job, dict]]:
    """[(job, inputs)] of the queues whose raid ended in an error, newest first. A city that is being raided again, or is
    in another queue, is no longer in them."""
    now = timezone.now()
    jobs = Job.objects.filter(account__organization=organization, game_account__server_id=server_id, action_code=1008)
    busy = {}
    for ga, raw in jobs.filter(status__in=ACTIVE).values_list("game_account_id", "inputs_json"):
        data = _inputs(raw)
        busy.setdefault(ga, set()).update([str(data.get("target_city_id") or ""), *(str(i["city"]) for i in data.get("raid_queue") or [])])
    out = []
    found = [(job, _inputs(job.inputs_json)) for job in jobs.filter(
        status="error", created_at__gte=now - timedelta(days=SHOWN_DAYS)).exclude(workflow__status="cancelled").exclude(
        workflow__archived_at__isnull=False).select_related("game_account", "account__node", "node").order_by("-created_at")]
    waiting = {str(pk) for pk in Workflow.objects.filter(status="waiting", archived_at=None, pk__in={
        i["workflow"] for _, data in found for i in data.get("raid_queue") or [] if i.get("workflow")}).values_list("pk", flat=True)}
    latest = dict(jobs.filter(game_account_id__in={job.game_account_id for job, _ in found}).order_by("created_at")
                  .values_list("game_account_id", "pk"))
    for job, data in found:
        if not data.get("target_city_id") or not data.get("raid_position") or data.get("_queue_successor") or data.get("_queue_closed"):
            continue
        taken = busy.get(job.game_account_id, set())
        data["raid_queue"] = [i for i in data.get("raid_queue") or [] if str(i["city"]) not in taken and i.get("workflow") in waiting]
        waiting -= {i["workflow"] for i in data["raid_queue"]}   # an older failure of the same queue does not show it again
        if not data["raid_queue"] and (str(data["target_city_id"]) in taken or latest[job.game_account_id] != job.pk or job.created_at < now - timedelta(days=ALONE_DAYS)):
            continue
        out.append((job, data))
    return out


def why_stopped(job) -> str:
    for message in JobLog.objects.filter(job=job, level__in=("warn", "error")).order_by("-created_at").values_list("message", flat=True)[:5]:
        for piece, text in REASONS:
            if piece in message:
                return text
    return "Terminou com erro"


def _locked(pk):
    job = Job.objects.select_for_update().select_related("account__node", "game_account", "node", "profile", "workflow").get(pk=pk)
    return job, _inputs(job.inputs_json)


def _save(job, data):
    job.inputs_json = json.dumps(data)
    job.save(update_fields=["inputs_json"])


@transaction.atomic
def resume(pk) -> str:
    """Put the queue back to work; the reason when it cannot. The raid that stopped goes on when its city can still be
    raided, otherwise the first one that can. Nobody leaves the queue for being on vacation now."""
    from apps.jobs.services.workflows import create_job_with_workflow
    from .raid_queue import _drop_reason, advance, next_workflow, reserve_workflow

    GameAccount.objects.select_for_update().get(pk=Job.objects.values_list("game_account_id", flat=True).get(pk=pk))
    job, data = _locked(pk)
    if job.status != "error" or data.get("_queue_successor") or data.get("_queue_closed"):
        return "A fila mudou. Confira a etapa atual."
    ga, now = job.game_account, timezone.now()
    head = head_item(data)
    live = list(Job.objects.select_for_update().filter(game_account=ga, action_code=1008, status__in=ACTIVE).order_by("created_at"))
    taken = set()
    for other in live:
        d = _inputs(other.inputs_json)
        taken |= {str(d.get("target_city_id")), *(str(i["city"]) for i in d.get("raid_queue") or [])}
    queue = [i for i in data.get("raid_queue") or [] if str(i["city"]) not in taken and Workflow.objects.filter(
        pk=i.get("workflow") or None, status="waiting", archived_at=None).exists()]
    if live:                                                     # one raid at a time: they go to the end of the queue at work
        at_work = next(((j, _inputs(j.inputs_json)) for j in live if _inputs(j.inputs_json).get("raid_position")
                        and not _inputs(j.inputs_json).get("_queue_successor") and j.status != "running"), None)
        if at_work is None:
            return f"{ga.name} está em outro saque. Tente de novo em alguns minutos."
        other, d = at_work
        back = []
        if str(head["city"]) not in taken and not _drop_reason(ga, head):
            back = [{k: v for k, v in head.items() if k != "workflow"}]
            reserve_workflow(ga, back[0])
        d["raid_queue"] = [*(d.get("raid_queue") or []), *back, *queue]
        _save(other, d)
        _save(job, {**data, "_queue_successor": str(other.pk)})
        return ""
    if not _drop_reason(ga, head):
        if not can_go_on(job, data):
            return "Atualize o agente desta conta para retomar."
        new = _again(job, {**data, "raid_queue": queue}, now=now, seconds=5, trigger="manual")
    else:
        reasons = {str(i["city"]): _drop_reason(ga, i) for i in queue}
        free = [i for i in queue if not reasons[str(i["city"])]]
        if not free:
            return f"Nenhum alvo pode ser roubado agora: {next(iter(reasons.values()), '') or _drop_reason(ga, head)}."
        data["raid_queue"] = free + [i for i in queue if reasons[str(i["city"])]]
        try:
            order = advance(job, data)
            new = create_job_with_workflow(
                account=job.account, game_account=ga, node=job.account.node, profile=job.profile, action_code=1008, inputs=order,
                timeout_sec=job.timeout_sec, explicit_workflow=next_workflow(job, order), status="scheduled",
                scheduled_for=now + timedelta(seconds=5), start_new_run=True, trigger_type="manual")
        except ValueError as exc:
            transaction.set_rollback(True)
            return str(exc)
    _save(job, {**data, "_queue_successor": str(new.pk)})
    return ""


@transaction.atomic
def close(pk) -> None:
    """The queue leaves the page, and what was waiting in it is cancelled."""
    job, data = _locked(pk)
    if job.status != "error" or data.get("_queue_successor"):
        return
    taken = {str(i.get("workflow")) for raw in Job.objects.filter(game_account_id=job.game_account_id, action_code=1008, status__in=ACTIVE)
             .values_list("inputs_json", flat=True) for i in _inputs(raw).get("raid_queue") or []}
    Workflow.objects.filter(pk__in=[i["workflow"] for i in data.get("raid_queue") or [] if i.get("workflow") and i["workflow"] not in taken],
                            game_account_id=job.game_account_id, root_job_id__isnull=True, status="waiting").update(
        status="cancelled", finished_at=timezone.now())
    _save(job, {**data, "_queue_closed": True})
