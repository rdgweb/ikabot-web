"""
Job list, detail, cancel, and bulk-delete views.
"""

import json
import re
from collections import Counter
import time
from datetime import datetime, timedelta, timezone as dt_timezone

from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Case, Count, Exists, F, IntegerField, Max, Min, OuterRef, Value, When, Window
from django.db.models.functions import Lower, RowNumber
from django.http import HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.db import models, transaction
from django.utils import timezone
from django.utils.timesince import timesince
from django.views import View
from django.views.generic import DetailView

from apps.accounts.avatars import avatar_url, initials
from apps.worldintel.models import WorldDumpIsland
from core.actions.constants import CATEGORY_META, CATEGORY_ORDER
from core.catalogs import get_building_info
from core.contracts import ACTION_CATALOG, RESOURCE_CHOICES
from core.mixins.views import FilterSortListView
from core.templatetags.hub_tags import status_badge_class
from ..filters import JobFilter, WorkflowFilter
from ..models import ConstructionResourceReservation, Job, JobLog, Workflow, WorkflowRun
from ..services import workflow_status
from ..services.log_format import LogContext, build_entries, fix_accents, human_duration, level_counts
from ..services.dispatch import dispatch_job
from ..services.workflows import create_job_with_workflow, ensure_workflow_for_job, workflow_type_info


RESOURCE_ICON_MAP = {
    "wood": ("Madeira", "game/resources/icon_wood.png"),
    "wine": ("Vinho", "game/resources/icon_wine.png"),
    "marble": ("Mármore", "game/resources/icon_marble.png"),
    "crystal": ("Cristal", "game/resources/icon_glass.png"),
    "sulfur": ("Enxofre", "game/resources/icon_sulfur.png"),
}

DONATION_TYPE_META = {
    "wood": {"label": "Floresta", "icon": "game/resources/icon_wood.png"},
    "resource": {"label": "Floresta", "icon": "game/resources/icon_wood.png"},
    "tradegood": {"label": "Bem comercial", "icon": "game/resources/icon_wine.png"},
}

DONATION_METHOD_META = {
    "1": "Excedente do armazém",
    "2": "% da produção no intervalo",
    "3": "Quantidade fixa",
}
DONATION_POST_PRODUCTION_META = {
    "preserve": "Manter % atual",
    "custom": "Usar % customizada",
}
SHRINE_GOD_META = {
    "god_pan": {"id": 1, "key": "pan", "label": "Pan", "subtitle": "Madeira", "icon": "game/gods/pan.png", "effect_icon": "game/resources/icon_wood.png"},
    "god_dionysus": {"id": 2, "key": "dionysus", "label": "Dionísio", "subtitle": "Vinho", "icon": "game/gods/dionysus.png", "effect_icon": "game/resources/icon_wine.png"},
    "god_tyche": {"id": 3, "key": "tyche", "label": "Tique", "subtitle": "Mármore", "icon": "game/gods/tyche.png", "effect_icon": "game/resources/icon_marble.png"},
    "god_plutus": {"id": 4, "key": "plutus", "label": "Pluto", "subtitle": "Ouro", "icon": "game/gods/plutus.png", "effect_icon": "game/gods/favor.png"},
    "god_theia": {"id": 5, "key": "theia", "label": "Teia", "subtitle": "Cristal", "icon": "game/gods/theia.png", "effect_icon": "game/resources/icon_glass.png"},
    "god_hephaestus": {"id": 6, "key": "hephaestus", "label": "Hefesto", "subtitle": "Enxofre", "icon": "game/gods/hephaestus.png", "effect_icon": "game/resources/icon_sulfur.png"},
}

CONSTRUCTION_QUEUE_STRATEGY_META = {
    "fifo": "Ordem do plano",
    "eta_first": "Menor ETA primeiro",
    "smart": "Balanceado (tempo + recursos)",
}
RESEARCH_BRANCH_META = {
    "seafaring": {"label": "Navegação Marítima", "subtitle": "Navios, porto e mar", "icon": "bi-water", "resource_icon": "game/resources/icon_wood.png"},
    "economy": {"label": "Economia", "subtitle": "Crescimento e recursos", "icon": "bi-coin", "resource_icon": "game/resources/icon_population.png"},
    "knowledge": {"label": "Ciência", "subtitle": "Academias e pesquisa", "icon": "bi-lightbulb", "resource_icon": "game/resources/icon_glass.png"},
    "military": {"label": "Militar", "subtitle": "Exército e defesa", "icon": "bi-shield-check", "resource_icon": "game/resources/icon_sulfur.png"},
    "mythology": {"label": "Mitologia", "subtitle": "Deuses e milagres", "icon": "bi-stars", "resource_icon": "game/gods/favor.png"},
}
SCIENTIST_TARGET_MODE_META = {
    "absolute": "Quantidade fixa",
    "percent_max": "% do máximo",
}


def _cancel_active_construction_reservations_for_jobs(job_qs) -> int:
    job_ids = list(job_qs.values_list("pk", flat=True))
    if not job_ids:
        return 0
    return ConstructionResourceReservation.objects.filter(
        job_id__in=job_ids,
        status="active",
    ).update(status="cancelled")


def _chain_jobs_qs(job: Job):
    root_id = job.root_job_id or job.pk
    return Job.objects.filter(
        models.Q(pk=root_id) | models.Q(root_job_id=root_id)
    )


_WORKFLOW_BORDER_COLOR = {
    "active": "var(--ik-sea)",
    "waiting": "#f59e0b",
    "problem": "var(--ik-bad)",
    "paused": "var(--ik-muted)",
    "finished": "var(--ik-good)",
    "cancelled": "var(--ik-line)",
    "draft": "var(--ik-line)",
}

_WORKFLOW_CANCELABLE = {"draft", "active", "paused", "waiting", "problem"}
_WORKFLOW_DELETABLE = {"finished", "cancelled"}


def _to_int(raw, default=0):
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _duration_human(seconds):
    if seconds in (None, ""):
        return ""
    seconds = max(0, _to_int(seconds, 0))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        minutes, rem = divmod(seconds, 60)
        return f"{minutes}min" if rem == 0 else f"{minutes}min {rem}s"
    if seconds < 86400:
        hours, rem = divmod(seconds, 3600)
        minutes = rem // 60
        return f"{hours}h" if minutes == 0 else f"{hours}h {minutes}min"
    days, rem = divmod(seconds, 86400)
    hours = rem // 3600
    return f"{days}d" if hours == 0 else f"{days}d {hours}h"


def _parse_json_object(raw, default=None):
    fallback = {} if default is None else default
    if isinstance(raw, dict):
        return raw
    if not raw:
        return fallback
    try:
        data = json.loads(raw)
    except Exception:
        return fallback
    return data if isinstance(data, dict) else fallback


def _job_log_context(job: Job) -> dict:
    """What the execution-log block of a job needs (N-91): lines ready to read and the level filters."""
    entries = build_entries(list(job.logs.order_by("created_at", "id")), context=LogContext.for_game_accounts([job.game_account_id]))
    note = ""
    if entries:
        first, last = entries[0]["log"].created_at, entries[-1]["log"].created_at
        lines = f"{len(entries)} linha{'s' if len(entries) != 1 else ''}"
        note = f"{lines} em {human_duration((last - first).total_seconds())}" if (last - first).total_seconds() >= 1 else lines
    return {"log_entries": entries, "log_levels": level_counts(entries), "log_note": note}


_DONATION_TYPE_LABELS = {
    "wood": "Madeira", "tradegood": "Bem de Luxo", "wine": "Vinho",
    "marble": "Mármore", "crystal": "Cristal", "sulfur": "Enxofre",
}


def _job_display(job: Job) -> tuple[str, str]:
    """(action name, what it is about) for a job listed inside a workflow."""
    try:
        inputs = json.loads(job.inputs_json or "{}")
    except Exception:
        inputs = {}
    if not isinstance(inputs, dict):
        inputs = {}
    display_name = ACTION_CATALOG.get(job.action_code, {}).get("name", f"Ação {job.action_code}")
    if job.action_code == 2 and inputs.get("monitor_mode") == "arrival_check":
        display_name = "Monitor de Chegada"
    city = inputs.get("city_name") or inputs.get("from_city_name") or inputs.get("to_city_name") or ""
    if job.action_code in {901, 902, 1006}:
        dtype_label = _DONATION_TYPE_LABELS.get(str(inputs.get("donation_type") or ""), "")
        if dtype_label:
            city = f"{city} — {dtype_label}" if city else dtype_label
    return display_name, city


# a cycle is as bad as its worst job: (job statuses that decide, label, color)
_CYCLE_STATUS = (
    ({"error"}, "Com erro", "var(--ik-bad)"),
    ({"running", "queued"}, "Em execução", "var(--ik-sea)"),
    ({"scheduled"}, "Aguardando", "#d97706"),
    ({"finished"}, "Concluído", "var(--ik-good)"),
    ({"cancelled"}, "Cancelado", "var(--ik-muted)"),
)
_CYCLE_JOB_LOG_LIMIT = 150


def _workflow_log_cycles(runs, context_for) -> list[dict]:
    """Logs of a workflow split by cycle (N-91): each run, its jobs, and each job's lines in order.

    `context_for(game_account_ids)` gives the LogContext (city names) once the jobs are known.
    """
    jobs = list(Job.objects.filter(workflow_run__in=runs).order_by("created_at"))
    logs_by_job: dict = {}
    for log in JobLog.objects.filter(job__in=jobs).order_by("created_at", "id"):
        logs_by_job.setdefault(log.job_id, []).append(log)
    context = context_for([job.game_account_id for job in jobs])
    jobs_by_run: dict = {}
    for job in jobs:
        jobs_by_run.setdefault(job.workflow_run_id, []).append(job)

    cycles = []
    for run in runs:
        run_jobs = jobs_by_run.get(run.pk, [])
        blocks = []
        for job in run_jobs:
            logs = logs_by_job.get(job.pk)
            if not logs:
                continue
            hidden = max(0, len(logs) - _CYCLE_JOB_LOG_LIMIT)
            name, city = _job_display(job)
            name = fix_accents(name)      # the catalog writes "Doacao em Loop"
            blocks.append({
                "job": job, "name": name, "city": city, "hidden": hidden,
                "entries": build_entries(logs[hidden:], context=context),
                "first_at": logs[0].created_at, "last_at": logs[-1].created_at,
            })
        if not blocks:
            continue
        blocks.sort(key=lambda block: block["first_at"])
        statuses = {job.status for job in run_jobs}
        status_label, color = "Concluído", "var(--ik-good)"
        for deciding, label, status_color in _CYCLE_STATUS:
            if statuses & deciding:
                status_label, color = label, status_color
                break
        entries = [entry for block in blocks for entry in block["entries"]]
        first_at = min(block["first_at"] for block in blocks)
        last_at = max(block["last_at"] for block in blocks)
        main = blocks[0]
        meta = CATEGORY_META.get(ACTION_CATALOG.get(main["job"].action_code, {}).get("category"), {})
        cycles.append({
            "run": run,
            "sequence": run.sequence,
            "title": f"{main['name']} — {main['city']}" if main["city"] else main["name"],
            "more_jobs": len(blocks) - 1,
            "status_label": status_label,
            "color": color,
            "image_url": static(meta["image"]) if meta.get("image") else "",
            "icon": meta.get("icon", "bi-gear"),
            "first_at": first_at,
            "last_at": last_at,
            "same_day": timezone.localtime(first_at).date() == timezone.localtime(last_at).date(),
            "duration": human_duration((last_at - first_at).total_seconds()),
            "errors": sum(1 for entry in entries if entry["fmt"]["level"] == "error"),
            "warnings": sum(1 for entry in entries if entry["fmt"]["level"] == "warn"),
            "lines": len(entries),
            "entries": entries,
            "blocks": blocks,
        })
    return cycles


def _action_meta(action_code: int) -> dict:
    return ACTION_CATALOG.get(int(action_code), {})


def _can_execute_now(job: Job) -> bool:
    if job.status != "scheduled":
        return False
    return bool(_action_meta(int(job.action_code)).get("allow_execute_now", True))


def _can_retry(job: Job) -> bool:
    if job.status != "error":
        return False
    return bool(_action_meta(int(job.action_code)).get("allow_retry", True))


def _can_restart(job: Job) -> bool:
    """Recomecar: recriar job cancelado/concluido com os mesmos inputs."""
    if job.status not in ("cancelled", "finished"):
        return False
    if _chain_has_active_job(job):
        return False
    return bool(_action_meta(int(job.action_code)).get("allow_retry", True))


def _chain_has_active_job(job: Job) -> bool:
    root_id = job.root_job_id or job.pk
    return (
        Job.objects.filter(models.Q(root_job_id=root_id) | models.Q(pk=root_id))
        .filter(status__in=("queued", "running", "scheduled"))
        .exists()
    )


def _is_stuck(job: Job) -> bool:
    """Job travado: running mas lease expirou ou heartbeat parou ha muito tempo."""
    if job.status != "running":
        return False
    now = timezone.now()
    if job.lease_expires_at and job.lease_expires_at < now:
        return True
    if job.last_heartbeat_at and (now - job.last_heartbeat_at).total_seconds() > 300:
        return True
    if not job.last_heartbeat_at and job.started_at and (now - job.started_at).total_seconds() > 600:
        return True
    return False


class JobListView(FilterSortListView):
    model = Job
    filterset_class = JobFilter
    template_name = "jobs/job_list.html"
    partial_template_name = "jobs/partials/job_table.html"
    paginate_by = 25
    ordering_fields = ["status", "action_code", "created_at", "started_at"]
    default_ordering = "-created_at"
    # Show only root jobs (root_job_id IS NULL) — child/rescheduled jobs are
    # hidden from the list and grouped under their root. Legacy jobs without
    # root_job_id are shown as-is (they predate the field).
    queryset = Job.objects.select_related("account", "game_account", "node").filter(
        root_job_id__isnull=True
    )

    def get_queryset(self):
        # N-201: the jobs marked for deletion leave the list at once (the server deletes them in the background)
        from apps.jobs.services import bulk_delete

        qs = super().get_queryset()
        pending = bulk_delete.pending_job_ids(self.request.user.pk)
        return qs.exclude(pk__in=pending) if pending else qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        page_jobs = list(context.get("page_obj").object_list if context.get("page_obj") else context.get("object_list", []))
        # N-59: the tech view shows only the job itself — no substituting a
        # descendant job's live status, no "ciclos anteriores" link to other
        # jobs. Both lookups are skipped here (their outputs are keyed by
        # root_job_id, which is meaningless once every row is its own group).
        active_descendants = {}
        chain_history_counts = {}
        recent_log_messages = self._load_recent_log_messages(page_jobs)
        grouped_rows = self._build_grouped_rows(page_jobs, active_descendants, chain_history_counts, recent_log_messages)
        context["grouped_rows"] = grouped_rows
        action_options = []
        seen_actions = set()
        full_jobs = context.get("object_list", [])
        for job in full_jobs:
            code = int(job.action_code)
            if code in seen_actions:
                continue
            seen_actions.add(code)
            action_options.append({
                "code": code,
                "label": self._action_name(code),
            })
        action_options.sort(key=lambda item: item["label"].lower())
        context["action_filter_options"] = action_options
        context["category_filter_options"] = self._category_filter_options(full_jobs)
        context["workflow_summary"] = self._workflow_summary(grouped_rows)
        context["job_view_mode"] = self.request.GET.get("view", "ops").strip().lower() or "ops"
        return context

    @staticmethod
    def _load_active_descendants(jobs):
        """For terminal root jobs on this page, fetch the latest active descendant.

        One extra query per page — returns {root_pk: latest_active_child}.
        """
        _TERMINAL = {"finished", "error", "cancelled"}
        terminal_pks = [j.pk for j in jobs if j.status in _TERMINAL]
        if not terminal_pks:
            return {}
        result = {}
        qs = (
            Job.objects.filter(
                root_job_id__in=terminal_pks,
                status__in=["queued", "running", "scheduled"],
            )
            .select_related("account", "game_account", "node")
            .order_by("root_job_id", "-created_at")
        )
        for child in qs:
            if child.root_job_id not in result:
                result[child.root_job_id] = child
        return result

    @staticmethod
    def _load_chain_history_counts(jobs):
        """Load only the number of child jobs for each root job on the page.

        Returns {root_pk: child_count}.
        The full child rows are fetched on demand via HTMX.
        """
        root_pks = [j.pk for j in jobs]
        if not root_pks:
            return {}
        rows = (
            Job.objects.filter(root_job_id__in=root_pks)
            .values("root_job_id")
            .annotate(total=Count("id"))
        )
        return {row["root_job_id"]: int(row["total"]) for row in rows}

    @staticmethod
    def _load_recent_log_messages(jobs, *, per_job=6):
        job_ids = [job.pk for job in jobs]
        if not job_ids:
            return {}
        rows = (
            JobLog.objects.filter(job_id__in=job_ids)
            .annotate(
                row_number=Window(
                    expression=RowNumber(),
                    partition_by=[F("job_id")],
                    order_by=F("created_at").desc(),
                )
            )
            .filter(row_number__lte=per_job)
            .order_by("job_id", "-created_at")
            .values_list("job_id", "message")
        )
        messages = {}
        for job_id, message in rows:
            messages.setdefault(job_id, []).append(message)
        return messages

    def _build_grouped_rows(self, jobs, active_descendants=None, chain_history_counts=None, recent_log_messages=None):
        parent_map = self._load_parent_map(jobs)
        active_descendants = active_descendants or {}
        chain_history_counts = chain_history_counts or {}
        recent_log_messages = recent_log_messages or {}
        grouped = {}
        ordered_keys = []

        for job in jobs:
            _jinputs = self._parse_inputs(job)
            action_name = self._action_name(job.action_code, _jinputs)
            city_label = self._city_label(job)
            resource_items = self._resource_items(job)
            root_job = self._resolve_root_job(job, parent_map)
            group_key = self._group_key(job, root_job)

            if group_key not in grouped:
                grouped[group_key] = {
                    "key": f"group-{len(ordered_keys)}",
                    "action_name": action_name,
                    "account_label": job.account.label,
                    "subaccount_label": self._subaccount_label(job),
                    "node_name": job.node.name,
                    "group_type": self._group_type(job),
                    "root_job": root_job,
                    "created_at": job.created_at,
                    "started_at": job.started_at,
                    "jobs": [],
                    "status_counts": Counter(),
                    "city_labels": [],
                    "resource_totals": Counter(),
                    "recent_log_messages": recent_log_messages,
                    # Latest active descendant when the root itself is terminal
                    "chain_active_job": active_descendants.get(root_job.pk),
                    # Child jobs are fetched on demand for history expand
                    "chain_history_count": int(chain_history_counts.get(root_job.pk, 0)),
                }
                ordered_keys.append(group_key)

            entry = grouped[group_key]
            entry["jobs"].append({
                "object": job,
                "city_label": city_label,
                "subaccount_label": self._subaccount_label(job),
                "resource_items": resource_items,
            })
            entry["status_counts"][job.status] += 1
            if city_label and city_label not in entry["city_labels"]:
                entry["city_labels"].append(city_label)
            for item in resource_items:
                entry["resource_totals"][item["key"]] += int(item["amount"])
            if job.created_at > entry["created_at"]:
                entry["created_at"] = job.created_at
            if job.started_at and (entry["started_at"] is None or job.started_at > entry["started_at"]):
                entry["started_at"] = job.started_at

        rows = []
        for key in ordered_keys:
            entry = grouped[key]
            city_labels = entry["city_labels"]
            entry["city_summary"] = self._city_summary(city_labels)
            entry["is_group"] = len(entry["jobs"]) > 1
            entry["total_jobs"] = len(entry["jobs"])
            entry["cycle_count"] = int(entry["chain_history_count"]) + 1
            # When root is terminal but chain is still active, reflect the active status
            chain_job = entry["chain_active_job"]
            if chain_job:
                display_counts = Counter({chain_job.status: 1})
            else:
                display_counts = entry["status_counts"]
            entry["effective_job"] = chain_job or entry["root_job"]
            entry["workflow_state"] = self._workflow_state(entry["effective_job"])
            entry["workflow_state_label"] = self._workflow_state_label(entry["workflow_state"])
            entry["status_summary"] = self._status_summary(display_counts)
            entry["status_badges"] = [(status, amount) for status, amount in display_counts.items()]
            if entry["group_type"] in {"construction", "transport"}:
                entry["resource_items"] = self._resource_items(entry["root_job"])
            else:
                entry["resource_items"] = self._resource_total_items(entry["resource_totals"])
            entry["transport_display"] = self._transport_display(
                entry["root_job"],
                child_jobs=[item["object"] for item in entry["jobs"][1:]],
            ) if entry["group_type"] == "transport" else {}
            entry["summary_lines"] = self._summary_lines(entry)
            entry["workflow_kind_label"] = self._workflow_kind_label(entry)
            entry["workflow_category"] = self._workflow_category(entry["root_job"])
            entry["workflow_category_label"] = self._workflow_category_label(entry["root_job"])
            entry["workflow_label"] = self._workflow_label(entry)
            entry["workflow_scope"] = self._workflow_scope(entry)
            entry["active_job_label"] = self._active_job_label(entry)
            entry["detail_job"] = entry["effective_job"]
            entry["progress_label"] = self._progress_label(entry)
            # Resolve scheduled_for for the column display
            if chain_job and chain_job.scheduled_for:
                entry["scheduled_for"] = chain_job.scheduled_for
            elif not entry["is_group"] and entry["jobs"][0]["object"].scheduled_for:
                entry["scheduled_for"] = entry["jobs"][0]["object"].scheduled_for
            else:
                # For groups: pick the earliest scheduled_for among scheduled jobs
                scheduled = [
                    item["object"].scheduled_for
                    for item in entry["jobs"]
                    if item["object"].status == "scheduled" and item["object"].scheduled_for
                ]
                entry["scheduled_for"] = min(scheduled) if scheduled else None
            rows.append(entry)
        return rows

    @staticmethod
    def _load_parent_map(jobs):
        # With root_job_id, we only need to fetch the root jobs themselves —
        # O(1) queries instead of N walks up the source_job_id chain.
        root_ids = {job.root_job_id for job in jobs if job.root_job_id}
        if not root_ids:
            return {}
        return Job.objects.select_related("account", "game_account", "node").in_bulk(root_ids)

    @staticmethod
    def _group_type(job):
        action_code = int(job.action_code)
        if action_code == 1002:
            return "construction"
        if action_code == 2:
            return "transport"
        return "single"

    def _resolve_root_job(self, job, parent_map):
        if job.root_job_id:
            return parent_map.get(job.root_job_id, job)
        return job

    def _group_key(self, job, root_job):
        # JobListView is the "tech" (raw) view — N-59: it must never aggregate
        # jobs together (no grouping by account/action/day, no linking to a
        # different job's status). Every job is its own, unjoined row here.
        return str(job.pk)

    @staticmethod
    def _action_name(action_code, inputs=None):
        action_info = ACTION_CATALOG.get(int(action_code))
        base = action_info["name"] if action_info else f"Ação #{action_code}"
        if not inputs:
            return base
        # Enrich label for donation loop actions
        _DONATION_TYPE_LABELS = {
            "wood": "Madeira",
            "tradegood": "Bem de Luxo",
            "wine": "Vinho",
            "marble": "Mármore",
            "crystal": "Cristal",
            "sulfur": "Enxofre",
        }
        if int(action_code) in {901, 902, 1006}:
            city = str(inputs.get("city_name") or inputs.get("city_id") or "").strip()
            dtype = str(inputs.get("donation_type") or "").strip()
            dtype_label = _DONATION_TYPE_LABELS.get(dtype, dtype)
            if city and dtype_label:
                return f"{base} — {city} — {dtype_label}"
            if city:
                return f"{base} — {city}"
        return base

    @staticmethod
    def _subaccount_label(job):
        if job.game_account:
            return job.game_account.name or job.game_account.server_id
        return job.account.label

    @staticmethod
    def _parse_inputs(job):
        try:
            return json.loads(job.inputs_json or "{}")
        except Exception:
            return {}

    @staticmethod
    def _bool_label(value):
        return "Sim" if bool(value) else "Não"

    @staticmethod
    def _category_filter_options(jobs):
        options = {}
        for job in jobs:
            meta = _action_meta(int(job.action_code))
            category_key = str(meta.get("category") or "").strip()
            if not category_key:
                continue
            options[category_key] = CATEGORY_META.get(category_key, {}).get("label", category_key.title())
        return [
            {"key": key, "label": label}
            for key, label in sorted(options.items(), key=lambda item: item[1].lower())
        ]

    @staticmethod
    def _workflow_state(job):
        if job.status in {"queued", "running", "scheduled"}:
            return "active"
        if job.status == "error":
            return "problem"
        if job.status == "finished":
            return "done"
        if job.status == "cancelled":
            return "stopped"
        return "done"

    @staticmethod
    def _workflow_state_label(state):
        return {
            "active": "Ativo",
            "problem": "Com problema",
            "done": "Concluído",
            "stopped": "Cancelado",
        }.get(state, "Desconhecido")

    @staticmethod
    def _workflow_category(job):
        return str(_action_meta(int(job.action_code)).get("category") or "").strip()

    @classmethod
    def _workflow_category_label(cls, job):
        category_key = cls._workflow_category(job)
        return CATEGORY_META.get(category_key, {}).get("label", "Operacional")

    def _workflow_kind_label(self, entry):
        if entry["group_type"] == "construction":
            return "Plano"
        if entry["group_type"] == "transport":
            return "Rota"
        if entry["is_group"]:
            return "Workflow agregado"
        return "Execução pontual"

    def _workflow_label(self, entry):
        root = entry["root_job"]
        action_name = self._action_name(root.action_code, self._parse_inputs(root))
        if entry["group_type"] in {"construction", "transport"}:
            return f"{action_name} operacional"
        if entry["is_group"]:
            return f"{action_name} agrupado"
        return action_name

    @staticmethod
    def _workflow_scope(entry):
        parts = [entry["account_label"]]
        if entry["subaccount_label"] and entry["subaccount_label"] != entry["account_label"]:
            parts.append(entry["subaccount_label"])
        if entry["city_summary"] and entry["city_summary"] != "-":
            parts.append(entry["city_summary"])
        return " / ".join(parts)

    def _active_job_label(self, entry):
        job = entry["effective_job"]
        if entry["chain_active_job"]:
            return f"Ciclo ativo #{str(job.pk)[:8]}"
        if entry["cycle_count"] > 1:
            return f"Último ciclo #{str(job.pk)[:8]}"
        return f"Job #{str(job.pk)[:8]}"

    @staticmethod
    def _progress_label(entry):
        if entry["group_type"] == "construction":
            summary_lines = entry.get("summary_lines") or []
            if summary_lines:
                return summary_lines[0]
        if entry["cycle_count"] > 1:
            return f"{entry['cycle_count']} ciclo(s) registrados"
        if entry["is_group"]:
            return f"{entry['total_jobs']} job(s) agregados nesta pagina"
        return "Execução única"

    @staticmethod
    def _workflow_summary(rows):
        summary = {
            "total": len(rows),
            "active": 0,
            "problem": 0,
            "done": 0,
            "stopped": 0,
            "scheduled": 0,
        }
        for row in rows:
            state = row.get("workflow_state")
            if state in summary:
                summary[state] += 1
            if row.get("scheduled_for"):
                summary["scheduled"] += 1
        return summary

    @classmethod
    def _transport_mode_label(cls, inputs):
        if str(inputs.get("monitor_mode") or "").strip().lower() == "arrival_check":
            return "Monitor de chegada"
        if any(_to_int(inputs.get(key), 0) > 0 for key in ("eta_queue_seconds", "eta_loading_seconds", "eta_travel_seconds", "eta_total_seconds")):
            return "Confirmação de chegada"
        return "Envio"

    @classmethod
    def _transport_eta_from_inputs(cls, inputs):
        eta_items = []
        mapping = (
            ("eta_queue_seconds", "Fila"),
            ("eta_loading_seconds", "Carregamento"),
            ("eta_travel_seconds", "Viagem"),
            ("eta_total_seconds", "ETA total"),
        )
        for key, label in mapping:
            raw = inputs.get(key)
            if raw in (None, "", 0, "0"):
                continue
            human = _duration_human(raw)
            if human:
                eta_items.append({"label": label, "seconds": _to_int(raw, 0), "human": human})
        return eta_items

    @classmethod
    def _extract_transport_eta_from_logs(cls, logs):
        for message in logs:
            if "ETA transporte:" not in message:
                continue
            found = {}
            for key, label in (
                ("fila", "Fila"),
                ("carregamento", "Carregamento"),
                ("viagem", "Viagem"),
                ("total", "ETA total"),
            ):
                match = re.search(rf"{key}=(\d+)s", message)
                if match:
                    found[label] = int(match.group(1))
            if found:
                return [
                    {"label": label, "seconds": seconds, "human": _duration_human(seconds)}
                    for label, seconds in found.items()
                ]
        return []

    @classmethod
    def _transport_load_label(cls, inputs):
        raw = str(inputs.get("transport_load_percent") or "").strip()
        return f"{raw}%" if raw else ""

    @classmethod
    def _transport_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 2:
            return {}

        child_jobs = list(child_jobs or [])
        logs = list(logs or [])
        route = cls._city_label(job)
        eta_items = cls._transport_eta_from_inputs(inputs)
        if not eta_items:
            for child in child_jobs:
                child_inputs = cls._parse_inputs(child)
                eta_items = cls._transport_eta_from_inputs(child_inputs)
                if eta_items:
                    break
        if not eta_items and logs:
            eta_items = cls._extract_transport_eta_from_logs(logs)

        next_check_seconds = 0
        for candidate in [inputs, *(cls._parse_inputs(child) for child in child_jobs)]:
            next_check_seconds = max(next_check_seconds, _to_int(candidate.get("next_check_seconds"), 0))
            if next_check_seconds:
                break

        dispatched_total = 0
        pending_total = 0
        baseline = inputs.get("sent_resources") if isinstance(inputs.get("sent_resources"), dict) else {}
        if baseline:
            dispatched_total = sum(_to_int(baseline.get(key), 0) for key in RESOURCE_ICON_MAP)
        else:
            dispatched_total = sum(_to_int(inputs.get(key), 0) for key in RESOURCE_ICON_MAP)
        if child_jobs:
            pending_total = sum(
                max(
                    0,
                    sum(_to_int(cls._parse_inputs(child).get(key), 0) for key in RESOURCE_ICON_MAP),
                )
                for child in child_jobs
                if str(cls._parse_inputs(child).get("monitor_mode") or "").strip().lower() != "arrival_check"
                and child.status in {"queued", "scheduled", "running"}
            )

        return {
            "route": route,
            "mode_label": cls._transport_mode_label(inputs),
            "load_label": cls._transport_load_label(inputs),
            "confirm_arrival": cls._bool_label(inputs.get("confirm_arrival", True)),
            "confirmation_margin_minutes": _to_int(inputs.get("confirmation_margin_minutes"), 0),
            "eta_items": eta_items,
            "next_check_human": _duration_human(next_check_seconds) if next_check_seconds else "",
            "dispatched_total": dispatched_total,
            "pending_total": pending_total,
            "is_monitor": str(inputs.get("monitor_mode") or "").strip().lower() == "arrival_check",
        }

    @classmethod
    def _donation_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        action_code = int(job.action_code)
        if action_code not in {901, 902, 1006}:
            return {}

        child_jobs = list(child_jobs or [])
        logs = list(logs or [])

        cities = []
        if inputs.get("city_name") or inputs.get("city_id"):
            cities.append(str(inputs.get("city_name") or inputs.get("city_id")).strip())
        elif isinstance(inputs.get("cities"), list):
            cities = [str(city).strip() for city in inputs.get("cities") if str(city).strip()]

        donation_raw = inputs.get("donation_type")
        donation_values = donation_raw if isinstance(donation_raw, list) else [donation_raw] if donation_raw else []
        donation_items = []
        seen_donation = set()
        for raw in donation_values:
            key = str(raw or "").strip().lower()
            meta = DONATION_TYPE_META.get(key)
            if not meta or key in seen_donation:
                continue
            seen_donation.add(key)
            donation_items.append({"key": key, **meta})

        next_check_seconds = 0
        for candidate in [inputs, *(cls._parse_inputs(child) for child in child_jobs)]:
            next_check_seconds = max(next_check_seconds, _to_int(candidate.get("next_check_seconds"), 0))
            if next_check_seconds:
                break

        modify_job_id = ""
        for message in reversed(logs):
            match = re.search(r"Ajuste de producao agendado: job=([0-9a-f-]{8,})", message)
            if match:
                modify_job_id = match.group(1)
                break

        finish_at_ts = _to_int(inputs.get("finish_at_ts"), 0)
        finish_eta_human = _duration_human(max(0, finish_at_ts)) if finish_at_ts and finish_at_ts < 8640000000 else ""

        return {
            "is_loop": action_code in {902, 1006},
            "cities": cities,
            "city_summary": cls._city_summary(cities),
            "donation_items": donation_items,
            "method_label": DONATION_METHOD_META.get(str(inputs.get("donation_method") or "").strip(), ""),
            "method_value": _to_int(inputs.get("method_value"), 0),
            "amount": _to_int(inputs.get("amount"), 0),
            "target_level": _to_int(inputs.get("target_level"), 0),
            "post_production_mode_label": DONATION_POST_PRODUCTION_META.get(str(inputs.get("post_production_mode") or "preserve").strip(), "Manter % atual"),
            "post_sawmill_percent": _to_int(inputs.get("post_sawmill_percent"), 0),
            "post_luxury_percent": _to_int(inputs.get("post_luxury_percent"), 0),
            "carry_over_amount": _to_int(inputs.get("carry_over_amount"), 0),
            "interval_minutes": _to_int(inputs.get("interval_minutes"), 0),
            "random_wait_minutes": _to_int(inputs.get("random_wait_minutes"), 0),
            "next_check_human": _duration_human(next_check_seconds) if next_check_seconds else "",
            "finish_at_ts": finish_at_ts,
            "finish_eta_human": finish_eta_human,
            "modify_job_id": modify_job_id,
        }

    @classmethod
    def _shrine_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        action_code = int(job.action_code)
        if action_code not in {5, 1007}:
            return {}

        logs = list(logs or [])
        selected_gods = []
        for field_name, meta in SHRINE_GOD_META.items():
            if bool(inputs.get(field_name)):
                selected_gods.append({
                    "field": field_name,
                    "id": meta["id"],
                    "label": meta["label"],
                    "subtitle": meta["subtitle"],
                    "icon": meta["icon"],
                    "effect_icon": meta["effect_icon"],
                })

        city_name = ""
        building_level = 0
        favor_before = 0
        favor_after = 0
        favor_needed = 0
        additional_cities = 0
        activated_names = []
        next_check_seconds = 0
        wait_reason = ""

        for message in logs:
            if message.startswith("Santuario: "):
                match = re.search(
                    r"Santuario:\s*(?P<city>.+?)\s*\|\s*nivel=(?P<level>\d+|\?)\s*\|\s*favor=(?P<favor>\d+)\s*\|\s*deuses=(?P<gods>.+?)\s*\|\s*cidades_extra=(?P<extra>\d+)",
                    message,
                )
                if match:
                    city_name = match.group("city").strip()
                    building_level = _to_int(match.group("level"), 0)
                    favor_before = _to_int(match.group("favor"), 0)
                    additional_cities = _to_int(match.group("extra"), 0)
            elif message.startswith("Favor doado para "):
                activated_names.append(message.split("Favor doado para ", 1)[-1].strip())
            elif "favor_restante=" in message:
                match = re.search(r"favor_restante=(\d+)", message)
                if match:
                    favor_after = _to_int(match.group(1), 0)
                next_match = re.search(r"proximo_em=(\d+)s", message)
                if next_match:
                    next_check_seconds = _to_int(next_match.group(1), 0)
            elif message.startswith("Favor insuficiente: "):
                match = re.search(r"atual=(\d+)\s*\|\s*necessario=(\d+)\s*\|\s*recheck_em=(\d+)s", message)
                if match:
                    favor_before = _to_int(match.group(1), 0)
                    favor_needed = _to_int(match.group(2), 0)
                    next_check_seconds = _to_int(match.group(3), 0)
                    wait_reason = "Aguardando favor suficiente"
            elif message.startswith("Loop do santuario aguardando favor: "):
                match = re.search(r"atual=(\d+)\s*\|\s*necessario=(\d+)\s*\|\s*proximo_em=(\d+)s", message)
                if match:
                    favor_before = _to_int(match.group(1), 0)
                    favor_needed = _to_int(match.group(2), 0)
                    next_check_seconds = _to_int(match.group(3), 0)
                    wait_reason = "Loop aguardando favor"
            elif "retry_em=" in message:
                match = re.search(r"retry_em=(\d+)s", message)
                if match:
                    next_check_seconds = _to_int(match.group(1), 0)
                    wait_reason = "Retry agendado"

        selected_names = [item["label"] for item in selected_gods]
        activation_count = len(activated_names) or len(selected_names)
        if not favor_needed and activation_count:
            favor_needed = activation_count * 100

        return {
            "is_loop": action_code == 1007,
            "mode_label": "Loop" if action_code == 1007 else "Execução única",
            "selected_gods": selected_gods,
            "selected_summary": ", ".join(selected_names) if selected_names else "Nenhum deus selecionado",
            "activated_names": activated_names,
            "city_name": city_name,
            "building_level": building_level,
            "favor_before": favor_before,
            "favor_after": favor_after,
            "favor_needed": favor_needed,
            "additional_cities": additional_cities,
            "favor_recheck_minutes": _to_int(inputs.get("favor_recheck_minutes"), 0),
            "cycle_hours": _to_int(inputs.get("cycle_hours"), 0),
            "next_check_human": _duration_human(next_check_seconds) if next_check_seconds else "",
            "wait_reason": wait_reason,
            "favor_delta": max(0, favor_before - favor_after) if favor_before and favor_after else 0,
        }

    @classmethod
    def _miracle_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 11:
            return {}

        logs = list(logs or [])
        city_name = str(inputs.get("city_name") or inputs.get("city") or "").strip()
        island_name = ""
        wonder_name = ""
        temple_level = 0
        activate_state = ""
        reason = ""
        effect = ""

        for message in logs:
            if message.startswith("Milagre: "):
                match = re.search(
                    r"Milagre:\s*(?P<city>.+?)\s*\|\s*ilha=(?P<island>.+?)\s*\|\s*templo=(?P<temple>\d+)\s*\|\s*wonder=(?P<wonder>.+?)\s*\|\s*estado=(?P<state>.+)$",
                    message,
                )
                if match:
                    city_name = match.group("city").strip()
                    island_name = match.group("island").strip()
                    temple_level = _to_int(match.group("temple"), 0)
                    wonder_name = match.group("wonder").strip()
                    activate_state = match.group("state").strip()
            elif message.startswith("Milagre indisponivel: "):
                reason = message.split("Milagre indisponivel: ", 1)[-1].strip()
            elif message.startswith("Milagre ativado: "):
                match = re.search(r"Milagre ativado:\s*(?P<wonder>.+?)\s*\|\s*efeito=(?P<effect>.+)$", message)
                if match:
                    wonder_name = match.group("wonder").strip()
                    effect = match.group("effect").strip()
            elif message.startswith("Regeneracao: "):
                reason = message.split("Regeneracao: ", 1)[-1].strip()

        return {
            "city_name": city_name,
            "island_name": island_name,
            "wonder_name": wonder_name,
            "temple_level": temple_level,
            "activate_state": activate_state,
            "reason": reason,
            "effect": effect,
        }

    @classmethod
    def _daily_login_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 6:
            return {}

        logs = list(logs or [])
        city_name = str(inputs.get("city_name") or inputs.get("city") or "").strip()
        favor_before = 0
        favor_after = 0
        favor_limit = 2500
        tasks_done = 0
        tasks_count = 0
        collectible_tasks = 0
        collected_tasks = []
        fountain_state = ""
        next_check_seconds = 0

        for message in logs:
            if message.startswith("Daily tasks: "):
                match = re.search(
                    r"cidade=(?P<city>.+?)\s*\|\s*favor=(?P<favor>\d+)\/(?P<limit>\d+)\s*\|\s*tarefas=(?P<done>\d+)\/(?P<count>\d+)\s*\|\s*coletaveis=(?P<collect>\d+)",
                    message,
                )
                if match:
                    city_name = match.group("city").strip()
                    favor_before = _to_int(match.group("favor"), 0)
                    favor_limit = _to_int(match.group("limit"), 2500)
                    tasks_done = _to_int(match.group("done"), 0)
                    tasks_count = _to_int(match.group("count"), 0)
                    collectible_tasks = _to_int(match.group("collect"), 0)
            elif message.startswith("Bonus diario enviado para "):
                city_name = message.split("Bonus diario enviado para ", 1)[-1].strip() or city_name
            elif message.startswith("Favor recolhido da task "):
                match = re.search(r"Favor recolhido da task\s+(\d+):\s*(.+)$", message)
                if match:
                    collected_tasks.append({
                        "task_id": _to_int(match.group(1), 0),
                        "name": match.group(2).strip(),
                    })
            elif message == "Fonte de ambrosia coletada":
                fountain_state = "Coletada"
            elif message == "Fonte de ambrosia nao estava ativa":
                fountain_state = "Inativa"
            elif message.startswith("Login diario concluido: "):
                match = re.search(
                    r"favor=(?P<favor>\d+)\/(?P<limit>\d+)\s*\|\s*tarefas=(?P<done>\d+)\/(?P<count>\d+)\s*\|\s*coletadas=(?P<collected>\d+)\s*\|\s*proximo_em=(?P<next>\d+)s",
                    message,
                )
                if match:
                    favor_after = _to_int(match.group("favor"), 0)
                    favor_limit = _to_int(match.group("limit"), favor_limit)
                    tasks_done = _to_int(match.group("done"), tasks_done)
                    tasks_count = _to_int(match.group("count"), tasks_count)
                    next_check_seconds = _to_int(match.group("next"), 0)

        return {
            "city_name": city_name,
            "collect_favor": cls._bool_label(inputs.get("collect_favor", True)),
            "collect_fountain": cls._bool_label(inputs.get("collect_fountain", True)),
            "fallback_interval_hours": _to_int(inputs.get("fallback_interval_hours"), 24),
            "reschedule_margin_minutes": _to_int(inputs.get("reschedule_margin_minutes"), 15),
            "favor_before": favor_before,
            "favor_after": favor_after,
            "favor_limit": favor_limit,
            "tasks_done": tasks_done,
            "tasks_count": tasks_count,
            "collectible_tasks": collectible_tasks,
            "collected_tasks": collected_tasks,
            "fountain_state": fountain_state,
            "next_check_human": _duration_human(next_check_seconds) if next_check_seconds else "",
        }

    @classmethod
    def _attack_alert_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 701:
            return {}

        interval_minutes = _to_int(inputs.get("interval_minutes"), 20)
        min_troops = _to_int(inputs.get("min_troops"), 0)
        min_fleet = _to_int(inputs.get("min_fleet"), 0)
        notify_telegram = cls._bool_label(inputs.get("notify_telegram", True))
        total_movements = 0
        hostile_count = 0
        matching_count = 0
        new_count = 0
        events = []
        last_error = ""

        for message in list(logs or []):
            if message.startswith("Advisor militar: "):
                match = re.search(
                    r"movimentos=(?P<total>\d+)\s*\|\s*hostis=(?P<hostile>\d+)\s*\|\s*alertaveis=(?P<matching>\d+)\s*\|\s*novos=(?P<new>\d+)",
                    message,
                )
                if match:
                    total_movements = _to_int(match.group("total"), 0)
                    hostile_count = _to_int(match.group("hostile"), 0)
                    matching_count = _to_int(match.group("matching"), 0)
                    new_count = _to_int(match.group("new"), 0)
            elif message.startswith("Ataque detectado: "):
                match = re.search(
                    r"Ataque detectado:\s*(?P<mission>.+?)\s*\|\s*(?P<origin_player>.+?)\s*\((?P<origin_city>.+?)\)\s*->\s*(?P<target_city>.+?)\s*\|\s*tropas=(?P<troops>\d+)\s*\|\s*frotas=(?P<fleet>\d+)\s*\|\s*eta=(?P<eta>.+)$",
                    message,
                )
                if match:
                    events.append({
                        "mission": match.group("mission").strip(),
                        "origin_player": match.group("origin_player").strip(),
                        "origin_city": match.group("origin_city").strip(),
                        "target_city": match.group("target_city").strip(),
                        "troops": _to_int(match.group("troops"), 0),
                        "fleet": _to_int(match.group("fleet"), 0),
                        "eta": match.group("eta").strip(),
                    })
            elif message.startswith("Falha ao varrer advisor militar: "):
                last_error = message.split("Falha ao varrer advisor militar: ", 1)[-1].strip()

        return {
            "interval_minutes": interval_minutes,
            "min_troops": min_troops,
            "min_fleet": min_fleet,
            "notify_telegram": notify_telegram,
            "total_movements": total_movements,
            "hostile_count": hostile_count,
            "matching_count": matching_count,
            "new_count": new_count,
            "events": events[:8],
            "last_error": last_error,
        }

    @classmethod
    def _research_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 18:
            return {}

        logs = list(logs or [])
        selected_branches = []
        for branch_type, meta in RESEARCH_BRANCH_META.items():
            if bool(inputs.get(f"branch_{branch_type}")):
                selected_branches.append({"type": branch_type, **meta})
        city_name = ""
        branch_name = ""
        next_name = ""
        cost_text = ""
        eta_human = ""
        next_check_seconds = 0
        state_label = "Sem leitura"
        discovered_name = ""
        reason = ""
        branch_summary = ""

        for message in logs:
            if message.startswith("Pesquisa global: "):
                match = re.search(r"cidade=(?P<city>.+?)\s*\|\s*ramos=(?P<summary>.+)$", message)
                if match:
                    city_name = match.group("city").strip()
                    branch_summary = match.group("summary").strip()
                    state_label = "Monitorando"
            elif message.startswith("Pesquisa aguardando pontos: "):
                match = re.search(
                    r"ramo=(?P<branch>.+?)\s*\|\s*pesquisa=(?P<next>.+?)\s*\|\s*custo=(?P<cost>.+?)\s*\|\s*eta=(?P<eta>.+?)\s*\|\s*proximo_em=(?P<next_check>\d+)s",
                    message,
                )
                if match:
                    branch_name = match.group("branch").strip()
                    next_name = match.group("next").strip()
                    cost_text = match.group("cost").strip()
                    eta_human = match.group("eta").strip()
                    next_check_seconds = _to_int(match.group("next_check"), 0)
                    state_label = "Aguardando pontos"
            elif message.startswith("Pesquisa concluida: "):
                match = re.search(
                    r"ramo=(?P<branch>.+?)\s*\|\s*descoberta=(?P<done>.+?)\s*\|\s*proxima=(?P<next>.+)$",
                    message,
                )
                if match:
                    branch_name = match.group("branch").strip()
                    discovered_name = match.group("done").strip()
                    next_name = match.group("next").strip()
                    state_label = "Concluída"
            elif message.startswith("Pesquisa encerrada: "):
                if "todos os ramos selecionados" in message.lower():
                    state_label = "Máximo atingido"
                    reason = "Todos os ramos marcados chegaram ao máximo."
                else:
                    branch_name = re.search(r"ramo=(.+?)\s*\|", message).group(1).strip() if re.search(r"ramo=(.+?)\s*\|", message) else branch_name
                    state_label = "Máximo atingido"
                    reason = "Esse ramo não possui mais tecnologias para descobrir."
            elif "retry_em=" in message:
                match = re.search(r"retry_em=(\d+)s", message)
                if match:
                    next_check_seconds = _to_int(match.group(1), 0)
                    state_label = "Retry agendado"
                    reason = "Houve falha operacional e o job vai tentar novamente."

        return {
            "city_name": city_name,
            "branch_name": branch_name,
            "selected_branches": selected_branches,
            "branch_summary": branch_summary,
            "next_name": next_name,
            "discovered_name": discovered_name,
            "cost_text": cost_text,
            "eta_human": eta_human,
            "fallback_interval_minutes": _to_int(inputs.get("fallback_interval_minutes"), 60),
            "ready_margin_minutes": _to_int(inputs.get("ready_margin_minutes"), 10),
            "next_check_human": _duration_human(next_check_seconds) if next_check_seconds else "",
            "state_label": state_label,
            "reason": reason,
        }

    @classmethod
    def _experiment_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 26:
            return {}

        logs = list(logs or [])
        city_name = cls._city_label(job)
        crystal = 0
        crystal_cost = 0
        points_gain = 0
        crystal_after = 0
        state_label = "Sem leitura"
        reason = ""

        for message in logs:
            if message.startswith("Academia: "):
                match = re.search(
                    r"cidade=(?P<city>.+?)\s*\|\s*cristal=(?P<crystal>\d+)\s*\|\s*ensaio=(?P<points>\d+)\s*RP\s*\|\s*custo=(?P<cost>\d+)\s*\|\s*status=(?P<status>.+)$",
                    message,
                )
                if match:
                    city_name = match.group("city").strip()
                    crystal = _to_int(match.group("crystal"), 0)
                    points_gain = _to_int(match.group("points"), 0)
                    crystal_cost = _to_int(match.group("cost"), 0)
                    reason = match.group("status").strip()
                    state_label = "Painel lido"
            elif message.startswith("Ensaio concluido: "):
                match = re.search(
                    r"cidade=(?P<city>.+?)\s*\|\s*ganho=(?P<points>\d+)\s*RP\s*\|\s*cristal_antes=(?P<before>\d+)\s*\|\s*cristal_depois=(?P<after>\d+)",
                    message,
                )
                if match:
                    city_name = match.group("city").strip()
                    points_gain = _to_int(match.group("points"), 0)
                    crystal = _to_int(match.group("before"), 0)
                    crystal_after = _to_int(match.group("after"), 0)
                    state_label = "Ensaio executado"
            elif "Falha ao conduzir ensaio:" in message:
                state_label = "Erro"
                reason = message.split("Falha ao conduzir ensaio:", 1)[-1].strip()

        return {
            "city_name": city_name,
            "use_athena_scroll": cls._bool_label(inputs.get("use_athena_scroll")),
            "pay_with_ambrosia": cls._bool_label(inputs.get("pay_with_ambrosia")),
            "crystal": crystal,
            "crystal_cost": crystal_cost,
            "crystal_after": crystal_after,
            "points_gain": points_gain,
            "state_label": state_label,
            "reason": reason,
        }

    @classmethod
    def _scientists_display(cls, job, *, child_jobs=None, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 27:
            return {}

        logs = list(logs or [])
        changed = []
        skipped = []
        failed = []
        for message in logs:
            if message.startswith("Cientistas ajustados: "):
                match = re.search(
                    r"cidade=(?P<city>.+?)\s*\|\s*antes=(?P<before>\d+)\s*\|\s*depois=(?P<after>\d+)",
                    message,
                )
                if match:
                    changed.append({
                        "city_name": match.group("city").strip(),
                        "before": _to_int(match.group("before"), 0),
                        "after": _to_int(match.group("after"), 0),
                    })
            elif message.startswith("Cientistas: "):
                match = re.search(
                    r"cidade=(?P<city>.+?)\s*\|\s*atual=(?P<current>\d+)\s*\|\s*alvo=(?P<target>\d+)\s*\|\s*max=(?P<max>\d+)\s*\|\s*cidadaos=(?P<citizens>\d+)",
                    message,
                )
                if match and not any(item["city_name"] == match.group("city").strip() for item in changed):
                    skipped.append({
                        "city_name": match.group("city").strip(),
                        "current": _to_int(match.group("current"), 0),
                        "target": _to_int(match.group("target"), 0),
                        "max": _to_int(match.group("max"), 0),
                        "citizens": _to_int(match.group("citizens"), 0),
                    })
            elif message.startswith("Falha ao ajustar cientistas em "):
                match = re.search(r"Falha ao ajustar cientistas em (?P<city>.+?): (?P<reason>.+)$", message)
                if match:
                    failed.append({
                        "city_name": match.group("city").strip(),
                        "reason": match.group("reason").strip(),
                    })

        return {
            "target_mode_label": SCIENTIST_TARGET_MODE_META.get(str(inputs.get("target_mode") or "absolute"), "Quantidade fixa"),
            "target_value": _to_int(inputs.get("target_value"), 0),
            "reserve_citizens": _to_int(inputs.get("reserve_citizens"), 0),
            "requested_cities": [str(city).strip() for city in (inputs.get("cities") or []) if str(city).strip()],
            "changed": changed,
            "skipped": skipped,
            "failed": failed,
            "state_label": "Ajustado" if changed and not failed else ("Parcial" if changed and failed else ("Erro" if failed else "Sem mudanças")),
        }

    @classmethod
    def _city_label(cls, job):
        inputs = cls._parse_inputs(job)

        city_name = str(inputs.get("city_name") or "").strip()
        city_id = str(inputs.get("city_id") or "").strip()
        plan = inputs.get("construction_plan_json")
        if isinstance(plan, list) and plan:
            city_names = []
            for step in plan:
                name = str(step.get("city_name") or step.get("city_id") or "").strip()
                if name and name not in city_names:
                    city_names.append(name)
            if len(city_names) == 1:
                return city_names[0]
            if city_names:
                return "Múltiplas"
        if city_name:
            return city_name
        if city_id:
            return city_id

        source_name = str(inputs.get("from_city_name") or "").strip()
        target_name = str(inputs.get("to_city_name") or "").strip()
        source_id = str(inputs.get("from_city") or "").strip()
        target_id = str(inputs.get("to_city") or "").strip()
        if source_name or source_id or target_name or target_id:
            origin = source_name or source_id or "?"
            destination = target_name or target_id or "?"
            return f"{origin} -> {destination}"

        cities = inputs.get("cities")
        if isinstance(cities, list) and cities:
            return "Múltiplas"
        return ""

    @classmethod
    def _resource_items(cls, job):
        inputs = cls._parse_inputs(job)

        items = []
        summary = inputs.get("construction_summary")
        if isinstance(summary, dict):
            planned_totals = summary.get("totals") or {}
            for key, (label, icon) in RESOURCE_ICON_MAP.items():
                lookup_key = "glas" if key == "crystal" else key
                amount = int(planned_totals.get(lookup_key, 0) or 0)
                if amount > 0:
                    items.append({"key": key, "label": label, "icon": icon, "amount": amount})
            if items:
                return items
        for key, (label, icon) in RESOURCE_ICON_MAP.items():
            amount = int(inputs.get(key, 0) or 0)
            if amount > 0:
                items.append({"key": key, "label": label, "icon": icon, "amount": amount})
        return items

    @staticmethod
    def _resource_total_items(counter):
        items = []
        for key in ["wood", "wine", "marble", "crystal", "sulfur"]:
            amount = int(counter.get(key, 0))
            if amount > 0:
                label, icon = RESOURCE_ICON_MAP[key]
                items.append({"key": key, "label": label, "icon": icon, "amount": amount})
        return items

    @staticmethod
    def _city_summary(city_labels):
        if not city_labels:
            return "-"
        if len(city_labels) == 1:
            return city_labels[0]
        return f"Múltiplas ({len(city_labels)})"

    @staticmethod
    def _status_summary(counter):
        parts = []
        for status in ["running", "queued", "scheduled", "finished", "error", "cancelled"]:
            amount = int(counter.get(status, 0))
            if amount:
                parts.append(f"{amount} {status}")
        return " | ".join(parts) if parts else "0"

    def _summary_lines(self, entry):
        if entry["group_type"] == "construction":
            return self._construction_summary_lines(entry)
        if entry["group_type"] == "transport":
            return self._transport_summary_lines(entry)
        return []

    def _construction_summary_lines(self, entry):
        root_job = entry["root_job"]
        inputs = self._parse_inputs(root_job)
        steps = inputs.get("construction_plan_steps") or inputs.get("construction_plan_json") or []
        if not isinstance(steps, list) or not steps:
            return []

        lines = [f"{len(steps)} etapa(s) no plano"]
        progress = _parse_json_object(getattr(root_job, "progress_json", "{}"))
        progress_meta = progress.get("metadata") if isinstance(progress.get("metadata"), dict) else {}
        waiting_items = progress_meta.get("waiting") if isinstance(progress_meta.get("waiting"), list) else []
        started_items = progress_meta.get("started") if isinstance(progress_meta.get("started"), list) else []
        if started_items:
            lines.append(f"{len(started_items)} obra(s) iniciada(s) no ultimo ciclo")
        if waiting_items:
            lines.append(f"{len(waiting_items)} cidade(s) em espera")
        current_message = ""
        blocker_message = ""

        for item in sorted(entry["jobs"], key=lambda row: row["object"].created_at, reverse=True):
            recent_logs = entry.get("recent_log_messages", {}).get(item["object"].pk, [])
            for msg in recent_logs:
                if "Evolucao iniciada:" in msg or "Construcao iniciada:" in msg:
                    current_message = msg.split(":", 1)[-1].strip()
                    break
            if current_message:
                break
            for msg in recent_logs:
                lowered = msg.lower()
                if "aguardando" in lowered or "sem recurso" in lowered or "obra" in lowered:
                    blocker_message = msg
                    break
            if blocker_message:
                break

        if current_message:
            lines.append(f"Atual: {current_message}")
        else:
            first = steps[0]
            lines.append(
                f"Meta: {first.get('building_name') or first.get('building_id')} -> {int(first.get('target_level') or 0)}"
            )
        if blocker_message:
            lines.append(f"Bloqueio: {blocker_message}")
        return lines

    def _transport_summary_lines(self, entry):
        root_job = entry["root_job"]
        inputs = self._parse_inputs(root_job)
        transport = self._transport_display(root_job, child_jobs=[item["object"] for item in entry["jobs"][1:]])
        route = transport.get("route") or self._city_label(root_job)
        lines = []
        if route and route != "-":
            lines.append(route)
        if transport.get("mode_label"):
            lines.append(transport["mode_label"])
        if transport.get("eta_items"):
            total_eta = next((item for item in transport["eta_items"] if item["label"] == "ETA total"), None)
            if total_eta:
                lines.append(f"ETA: {total_eta['human']}")
        if transport.get("next_check_human"):
            lines.append(f"Próximo check: {transport['next_check_human']}")
        if inputs.get("monitor_mode") == "arrival_check":
            lines.append("Monitor de chegada")
        else:
            amount = sum(int(inputs.get(key, 0) or 0) for key in ("wood", "wine", "marble", "crystal", "sulfur"))
            if amount:
                lines.append(f"Remessa raiz: {amount:,}")
        if transport.get("pending_total"):
            lines.append(f"Pendente: {transport['pending_total']:,}")
        if entry["status_counts"].get("scheduled") and not entry["status_counts"].get("running"):
            lines.append("Aguardando chegada ou continuação")
        return lines


    @staticmethod
    def _workshop_display(job):
        """N-419: what Melhorar Unidades is set to research, so a job and its preset can be compared at a glance."""
        if int(job.action_code) != 1203:
            return None
        from .create import WORKSHOP_UNITS_UI

        inputs = _parse_json_object(job.inputs_json or "{}")
        names = {unit["key"]: unit for unit in WORKSHOP_UNITS_UI}
        units = []
        for target in inputs.get("unit_targets") or []:
            if not isinstance(target, dict) or target.get("key") not in names:
                continue
            branches = [name + (f" até {target[field]}" if target[field] else "")
                        for field, name in (("attack_max", "ataque"), ("defense_max", "defesa"), ("capacity_max", "carga"))
                        if target.get(field) is not None]
            units.append({"name": names[target["key"]]["name"], "icon": names[target["key"]].get("icon"), "text": " · ".join(branches)})
        orders = {"offensive_first": "Ataque primeiro", "defensive_first": "Defesa primeiro",
                  "shortest_first": "Menor tempo primeiro", "cheapest_first": "Menor custo primeiro"}
        return {"units": units, "order": orders.get(str(inputs.get("priority_mode") or "offensive_first"), ""),
                "crystal": int(inputs.get("min_crystal_reserve") or 0), "gold": int(inputs.get("min_gold_reserve") or 0)}

    @staticmethod
    def _train_display(job):
        if int(job.action_code) != 1005:
            return {}
        try:
            inputs = json.loads(job.inputs_json or "{}")
        except Exception:
            return {}

        from apps.game.models import AccountSnapshot
        from core.catalogs import TRAINING_UNITS, UNIT_ICON_MAP
        building_type = str(inputs.get("building_type") or "troops")
        mode = str(inputs.get("mode") or "once")
        maintain_scope = str(inputs.get("maintain_scope") or "local")
        city_id = inputs.get("city_id")
        city_ids = inputs.get("city_ids") or []
        city_targets_raw = inputs.get("city_targets") or {}

        catalog = {str(u["id"]): u for bt in TRAINING_UNITS.values() for u in bt}

        def _make_rows(units_dict):
            rows = []
            tots = {"wood": 0, "sulfur": 0, "wine": 0, "crystal": 0, "upkeep": 0}
            for uid_str, qty in units_dict.items():
                qty = int(qty or 0)
                if qty <= 0:
                    continue
                meta = catalog.get(str(uid_str)) or {}
                name = meta.get("name") or f"Unidade {uid_str}"
                icon_path = UNIT_ICON_MAP.get(name) or UNIT_ICON_MAP.get(meta.get("css") or "") or ""
                row = {
                    "name": name, "qty": qty, "icon": icon_path,
                    "wood": (meta.get("wood") or 0) * qty,
                    "sulfur": (meta.get("sulfur") or 0) * qty,
                    "wine": (meta.get("wine") or 0) * qty,
                    "crystal": (meta.get("crystal") or 0) * qty,
                    "upkeep": (meta.get("upkeep") or 0) * qty,
                }
                rows.append(row)
                for res in ("wood", "sulfur", "wine", "crystal", "upkeep"):
                    tots[res] += row[res]
            return rows, tots

        # Per-city breakdown for selected_custom
        city_breakdown = []
        if maintain_scope == "selected_custom" and city_ids:
            uniform_target = inputs.get("target_garrison") or {}
            for cid in city_ids:
                # Use custom target if available, else fall back to uniform
                ct = city_targets_raw.get(str(cid)) or uniform_target
                if ct:
                    rows, tots = _make_rows(ct)
                    label = "custom" if str(cid) in city_targets_raw else "padrao"
                    if rows:
                        city_breakdown.append({"city_id": str(cid), "unit_rows": rows, "totals": tots, "label": label})

        # Fallback: uniform target or once units
        units_raw = inputs.get("units") or inputs.get("target_garrison") or {}
        unit_rows, totals = _make_rows(units_raw)

        # N-138: keeping a garrison in several cities: the target of every city added up, what they have now
        # (last snapshot) and what is missing — the cost is the cost of what is missing
        city_names, garrison = {}, {}
        snapshot = AccountSnapshot.objects.filter(game_account_id=job.game_account_id).first() if job.game_account_id else None
        if snapshot:
            for city in (snapshot.cities if isinstance(snapshot.cities, list) else []):
                if isinstance(city, dict) and city.get("id") is not None:
                    city_names[str(city["id"])] = str(city.get("name") or city["id"])
            for city_mil in ((snapshot.military or {}).get("by_city") or []):
                if isinstance(city_mil, dict) and city_mil.get("city_id") is not None:
                    garrison[str(city_mil["city_id"])] = city_mil.get("fleet" if building_type == "fleet" else "troops") or {}
        for entry in city_breakdown:
            entry["city_name"] = city_names.get(entry["city_id"], f"Cidade {entry['city_id']}")
        maintain_rows, maintain_totals = [], {}
        if mode == "maintain":
            cities = [str(c) for c in city_ids] if city_ids else ([str(city_id)] if city_id else [])
            uniform = {str(k): int(v or 0) for k, v in (inputs.get("target_garrison") or {}).items() if int(v or 0) > 0}
            custom = maintain_scope == "selected_custom"
            unit_ids = list(uniform)
            if custom:
                for targets in city_targets_raw.values():
                    unit_ids += [str(k) for k in (targets or {}) if str(k) not in unit_ids]
            maintain_totals = {"target": 0, "current": 0, "need": 0, "wood": 0, "sulfur": 0, "wine": 0, "crystal": 0, "upkeep": 0,
                               "citizens": 0, "population": 0}
            # N-332: citizens per unit as the account's barracks/shipyard shows them (read by the Manter job)
            base = (snapshot.base_snapshot or {}) if snapshot else {}
            costs_key = "unit_costs_fleet" if building_type == "fleet" else "unit_costs_troops"
            live_costs = ((base.get(costs_key) or {}).get("units") or {}) if isinstance(base.get(costs_key), dict) else {}
            citizens_known = bool(live_costs)
            free_citizens = 0
            for city in (snapshot.cities if snapshot and isinstance(snapshot.cities, list) else []):
                if isinstance(city, dict) and str(city.get("id")) in cities:
                    free_citizens += int(city.get("free_citizens") or 0)
            for uid in unit_ids:
                meta = catalog.get(uid) or {}
                name = meta.get("name") or f"Unidade {uid}"
                per_city = []
                for cid in cities:
                    targets = (city_targets_raw.get(cid) or uniform) if custom else uniform
                    per_city.append(int(targets.get(uid) or 0))
                target = sum(per_city)
                # the snapshot keeps some cities by unit name and others (patched by the agent) by unit id
                def have(cid, name=name, uid=uid):
                    city = garrison.get(cid) or {}
                    return int(city.get(name) or city.get(uid) or 0)

                current = sum(have(cid) for cid in cities) if snapshot else None
                need = sum(max(0, t - have(cid)) for t, cid in zip(per_city, cities))
                row = {
                    "name": name, "icon": UNIT_ICON_MAP.get(name) or UNIT_ICON_MAP.get(meta.get("css") or "") or "",
                    "per_city": per_city[0] if per_city and len(set(per_city)) == 1 else None,
                    "target": target, "current": current, "need": need,
                    "wood": (meta.get("wood") or 0) * need, "sulfur": (meta.get("sulfur") or 0) * need,
                    "wine": (meta.get("wine") or 0) * need, "crystal": (meta.get("crystal") or 0) * need,
                    "upkeep": (meta.get("upkeep") or 0) * target,
                }
                per_unit = int((live_costs.get(uid) or {}).get("citizens") or 0)
                row["citizens"] = per_unit * need if citizens_known else None
                row["population"] = per_unit * target
                maintain_rows.append(row)
                for key in ("target", "need", "wood", "sulfur", "wine", "crystal", "upkeep"):
                    maintain_totals[key] += row[key]
                maintain_totals["citizens"] += row["citizens"] or 0
                maintain_totals["population"] += row["population"]
                maintain_totals["current"] += current or 0

        return {
            "unit_rows": unit_rows,
            "totals": totals,
            "maintain_rows": maintain_rows,
            "maintain_totals": maintain_totals,
            "citizens_known": bool(mode == "maintain" and citizens_known),
            "free_citizens": free_citizens if mode == "maintain" else 0,
            "has_snapshot": snapshot is not None,
            "city_breakdown": city_breakdown,
            "building_type": building_type,
            "mode": mode,
            "maintain_scope": maintain_scope,
            "city_id": city_id,
            "city_count": len(city_ids) if city_ids else (1 if city_id else 0),
        }

    @staticmethod
    def _station_display(job):
        if int(job.action_code) != 1202:
            return {}
        try:
            inputs = json.loads(job.inputs_json or "{}")
        except Exception:
            return {}

        from core.catalogs import TRAINING_UNITS, UNIT_ICON_MAP
        catalog = {str(u["id"]): u for bt in TRAINING_UNITS.values() for u in bt}
        units_raw = inputs.get("units") or {}

        unit_rows = []
        for uid_str, qty in units_raw.items():
            qty = int(qty or 0)
            if qty <= 0:
                continue
            meta = catalog.get(str(uid_str)) or {}
            name = meta.get("name") or f"Unidade {uid_str}"
            uid = int(uid_str)
            unit_type = "fleet" if 200 <= uid < 300 else "troops"
            icon_path = UNIT_ICON_MAP.get(name) or UNIT_ICON_MAP.get(meta.get("css") or "") or ""
            unit_rows.append({"name": name, "qty": qty, "type": unit_type, "icon": icon_path})

        return {
            "unit_rows": unit_rows,
            "from_city_id": inputs.get("from_city_id"),
            "to_city_id": inputs.get("to_city_id"),
        }

    @classmethod
    def _barbarians_display(cls, job):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 19:
            return None
        # N-179: each island's village as the job saw it in the last round, and what the chain has taken so far
        from datetime import datetime, timezone as dt_timezone

        from apps.espionage.api.views import _ID_TO_NAME
        from core.catalogs import get_unit_info

        island_ids = [s.strip() for s in str(inputs.get("island_ids") or "").split(",") if s.strip()]
        state = inputs.get("islands_state") if isinstance(inputs.get("islands_state"), dict) else {}
        if str(inputs.get("all_islands") or "").lower() in {"1", "true", "on", "yes"} and any(i in state for i in island_ids):
            # N-194: "todas as ilhas" — the job skips the ones another job farms: show the ones it does
            island_ids = [i for i in island_ids if i in state]
        names = {}
        for island_id, name, x, y in (WorldDumpIsland.objects.filter(island_id__in=island_ids).order_by("dump__captured_at")
                                      .values_list("island_id", "name", "x", "y")):
            names[island_id] = (name, f"{x}:{y}")
        labels = {"ready": ("pronta", "good"), "attacking": ("atacada", "sea"), "battle": ("em batalha", "sea"),
                  "rebuilding": ("em reconstrução", "gold"), "moving": ("tropas a caminho", "sea"),
                  "collecting": ("coletando", "sea")}
        def units(raw) -> list[dict]:
            out = []
            for uid, qty in (raw or {}).items():
                if not str(uid).isdigit() or not int(qty or 0):
                    continue
                name = _ID_TO_NAME.get(int(uid), str(uid))
                out.append({"name": name, "qty": int(qty), "icon": static(get_unit_info(name)["icon"])})
            return sorted(out, key=lambda u: -u["qty"])

        islands = []
        for island_id in island_ids:
            st = state.get(island_id) or {}
            troops = units(st.get("last_troops"))
            plan = st.get("attack_plan") if isinstance(st.get("attack_plan"), dict) else {}
            attacked_at = _to_int(st.get("attacked_at"), 0)
            reinforcement = st.get("last_reinforcement") if isinstance(st.get("last_reinforcement"), dict) else {}
            if _to_int(reinforcement.get("at"), 0) < attacked_at:
                reinforcement = {}
            battles = []
            for b in [b for b in (st.get("battles") or []) if isinstance(b, dict)][-8:][::-1]:
                lost = units(b.get("losses"))
                battles.append({**b, "lost_units": lost, "lost_total": sum(u["qty"] for u in lost)})
            end = _to_int(st.get("rebuild_end"), 0)
            label, tone = labels.get(st.get("status") or "", ("aguardando a primeira rodada", "muted"))
            elsewhere = {}
            for e in st.get("trained_elsewhere") or []:
                for u, q in ((e or {}).get("units") or {}).items():
                    elsewhere[u] = elsewhere.get(u, 0) + _to_int(q, 0)
            route = st.get("route") if isinstance(st.get("route"), dict) else {}
            incoming = st.get("incoming") if isinstance(st.get("incoming"), dict) else {}
            incoming_eta = _to_int(incoming.get("eta"), 0)
            islands.append({
                "id": island_id, "name": names.get(island_id, ("", ""))[0], "coords": names.get(island_id, ("", ""))[1],
                "level": st.get("level"), "label": label, "tone": tone, "town": st.get("town") or "",
                "attacks": _to_int(st.get("attacks"), 0), "loots": _to_int(st.get("loots"), 0),
                "looted": _to_int(st.get("looted"), 0), "gold": _to_int(st.get("gold"), 0),
                "village_resources": _to_int(st.get("village_resources"), 0), "village_gold": _to_int(st.get("village_gold"), 0),
                "last_ships": _to_int(st.get("last_ships"), 0), "troops": troops,
                "troops_total": sum(t["qty"] for t in troops),
                "plan_rounds": plan.get("rounds"), "plan_morale": plan.get("morale_end"),
                "plan_losses": units(plan.get("losses")),
                "plan_losses_total": sum(_to_int(q, 0) for q in (plan.get("losses") or {}).values()),
                "reinforcement": units(reinforcement.get("army")),
                "reinforcements": _to_int(st.get("reinforcements"), 0),
                "attacked_at": datetime.fromtimestamp(st["attacked_at"], tz=dt_timezone.utc) if st.get("attacked_at") else None,
                "rebuild_end": datetime.fromtimestamp(end, tz=dt_timezone.utc) if end else None,
                "battles": battles,
                "elsewhere": units(elsewhere),
                "incoming": units(incoming.get("units")) if incoming_eta > datetime.now().timestamp() else [],
                "incoming_eta": datetime.fromtimestamp(incoming_eta, tz=dt_timezone.utc) if incoming_eta else None,
                "journey_minutes": round(_to_int(route.get("journey_seconds"), 0) / 60) if route.get("journey_seconds") else None,
                **cls._barbarian_farm(st, inputs),
            })
        from apps.combat.services.reservations import parse_reserve

        town_names = {}
        try:
            from apps.game.models import AccountSnapshot

            snap = AccountSnapshot._base_manager.filter(game_account_id=job.game_account_id).only("cities").first()
            town_names = {str(c.get("id")): c.get("name") or str(c.get("id")) for c in (snap.cities if snap else []) or []
                          if isinstance(c, dict)}
        except Exception:  # noqa: BLE001 - ids instead of names
            town_names = {}
        reserved = [{"city": town_names.get(c, c), "units": units(u)} for c, u in parse_reserve(inputs.get("reserve_units")).items()]
        army_city = str(inputs.get("army_city") or "")
        return {
            "islands": islands,
            "total_attacks": _to_int(inputs.get("total_attacks"), 0),
            "total_loots": _to_int(inputs.get("total_loots"), 0),
            "loot_total": _to_int(inputs.get("loot_total"), 0),
            "gold_total": _to_int(inputs.get("gold_total"), 0),
            "max_level": _to_int(inputs.get("max_barb_level"), 9),
            "army_city": town_names.get(army_city, army_city) if army_city else "",
            "reserved": reserved,
        }

    @staticmethod
    def _barbarian_farm(st: dict, inputs: dict) -> dict:
        """N-182: per level, from the battles fought, what the farm takes and costs (losses priced as training them
        again) and the profit per hour; the village's measured decay; the level the farm keeps."""
        from apps.combat.services import farm_value
        from apps.combat.services.barbarian_planner import citizen_value, sustainable_citizens

        per_unit = {str(u): int(c) for u, c in (st.get("unit_citizens") or {}).items()}
        pop = st.get("population") or {}
        # N-194: everything in gold: each resource by its market value, each citizen by the tax it stops paying
        values = st.get("resource_values") if isinstance(st.get("resource_values"), dict) else farm_value.resource_values()
        per_citizen = citizen_value(pop)
        names = {"wood": "madeira", "wine": "vinho", "marble": "mármore", "crystal": "cristal", "sulfur": "enxofre"}

        def lost_gold(uid, qty) -> float:
            return (farm_value.unit_value(int(uid), values) + max(1, per_unit.get(str(uid), 1)) * per_citizen) * int(qty)

        book: dict[int, dict] = {}
        for entry in st.get("ledger") or []:
            if not isinstance(entry, dict) or entry.get("loot") is None or not entry.get("level"):
                continue
            row = book.setdefault(int(entry["level"]), {"n": 0, "loot": 0, "gold": 0, "cost": 0.0, "rounds": 0, "cycle": 0, "cycles": 0,
                                                        "citizens": 0, "value": 0.0, "got": {}, "need": {}, "seen": 0})
            row["n"] += 1
            row["citizens"] += sum(max(1, per_unit.get(str(u), 1)) * int(q) for u, q in (entry.get("losses") or {}).items())
            row["loot"] += int(entry.get("loot") or 0)
            row["gold"] += int(entry.get("gold") or 0)
            row["value"] += farm_value.loot_value(entry.get("loot_by_resource"), int(entry.get("gold") or 0), values,
                                                  total=int(entry.get("loot") or 0))
            row["cost"] += sum(lost_gold(u, q) for u, q in (entry.get("losses") or {}).items())
            if entry.get("loot_by_resource"):
                row["seen"] += 1
                for name, qty in farm_value.as_resources(entry["loot_by_resource"]).items():
                    row["got"][name] = row["got"].get(name, 0) + qty
                for name, qty in farm_value.losses_resources(entry.get("losses") or {}).items():
                    row["need"][name] = row["need"].get(name, 0) + qty
            row["rounds"] += int(entry.get("rounds") or 0)
            if entry.get("cycle_minutes"):
                row["cycle"] += int(entry["cycle_minutes"])
                row["cycles"] += 1
        rows = []
        for level in sorted(book):
            r = book[level]
            n = r["n"]
            cycle = round(r["cycle"] / r["cycles"]) if r["cycles"] else None
            profit = (r["value"] - r["cost"]) / n
            citizens = round(r["citizens"] / n)
            limit = sustainable_citizens(pop, cycle)
            rows.append({"level": level, "battles": n, "loot": r["loot"] // n, "gold": r["gold"] // n, "cost": round(r["cost"] / n),
                         "rounds": round(r["rounds"] / n, 1), "cycle": cycle, "cycle_h": f"{cycle // 60}h{cycle % 60:02d}" if cycle else "",
                         "profit": round(profit), "per_hour": round(profit * 60 / cycle) if cycle else None,
                         "citizens": citizens, "citizens_limit": limit,
                         "sustainable": None if limit is None else citizens <= limit,
                         "short": [names[k] for k in farm_value.RESOURCES if r["need"].get(k, 0) > r["got"].get(k, 0)] if r["seen"] else []})
        best = max((r for r in rows if r["per_hour"] is not None), key=lambda r: r["per_hour"], default=None)
        top = max([r["per_hour"] for r in rows if r["per_hour"]] or [0])
        for r in rows:
            r["bar"] = round(100 * max(0, r["per_hour"] or 0) / top) if top else 0
        decay = [d for d in (st.get("decay") or []) if isinstance(d, dict)]
        auto = str(inputs.get("target_auto") or "").lower() in {"1", "true", "on", "yes"}
        target = st.get("ideal_level") if auto and st.get("ideal_level") else int(inputs.get("target_level") or 0)
        population = None
        if pop.get("max"):
            occupied, room = int(pop.get("occupied") or 0), int(pop.get("max") or 0)
            population = {"citizens": int(pop.get("citizens") or 0), "occupied": occupied, "max": room,
                          "pct": round(100 * occupied / room) if room else 0, "growth": float(pop.get("growth") or 0),
                          "short": sum(int(q) for q in (st.get("retrain_short") or {}).values()),
                          "per_cycle": sustainable_citizens(pop, st["cycle_minutes"] if int(st.get("cycle_minutes") or 0) >= 60 else 180)}
        # the last loot against what training its battle's losses again takes, resource by resource
        cover = None
        for entry in reversed([e for e in (st.get("ledger") or []) if isinstance(e, dict)]):
            if entry.get("loot_by_resource"):
                cover = {"level": entry.get("level"),
                         "rows": [{**c, "name": names[c["resource"]]} for c in farm_value.coverage(entry["loot_by_resource"], entry.get("losses") or {})]}
                break
        return {"farm_book": rows, "farm_best": best["level"] if best else None, "farm_population": population,
                "farm_cover": cover, "resource_values": values,
                "decay_hours": round(sum(d["hours"] for d in decay) / len(decay), 1) if decay else None,
                "decay_count": len(decay), "farm_target": target or None, "farm_auto": auto,
                "waiting_level": st.get("waiting_level")}

    @classmethod
    def _piracy_plan(cls, job):
        """N-211: with the account in the month's piracy plan, the agent follows the plan, not convert_mode: what it does."""
        from apps.piracy import services as piracy

        try:
            plan = piracy.plan_for(job.game_account) if getattr(job, "game_account_id", None) else None
        except Exception:
            return None
        if not plan:
            return None
        names = {"champion": "campeã", "passer": "passagem", "origin": "origem"}
        if plan.get("waiting"):
            from django.utils import timezone as _tz

            text = f"plano começa {_tz.localtime(plan['month'].starts_at):%d/%m %H:%M}; segura os pontos até lá"
        elif plan["convert_all"]:
            text = "converte tudo e junta os pontos"
        elif plan["final"]:
            text = "segura os pontos (fase final: não converte)"
        elif plan.get("convert_total") is not None:
            # N-263: the crew plan — what it converts, a part at each mission, until its passer day
            if plan["convert_total"]:
                from django.utils import timezone as _tz
                from datetime import datetime as _dt, timezone as _utc

                by = _tz.localtime(_dt.fromtimestamp(plan["convert_by"], tz=_utc.utc))
                text = (f"converte {plan['convert_total']:,} aos poucos até {by:%d/%m %H:%M} "
                        f"(força {plan['convert_target']:,} no dia de passagem)").replace(",", ".")
            else:
                text = "segura os pontos (força do dia de passagem já alcançada)"
        elif plan["role"] == "passer":
            # N-255: a passer converts ahead, at its turn, only the least that beats an origin
            if plan.get("preconvert_points"):
                text = f"converte {plan['preconvert_points']:,} pontos para vencer {plan['preconvert_target']}".replace(",", ".")
            else:
                text = "já vence as origens; segura os pontos"
        elif not plan["share_percent"]:
            text = "segura os pontos"
        else:
            low = max(0, plan["share_percent"] - piracy.SHARE_JITTER_DOWN)
            text = f"converte {low}-{plan['share_percent'] + piracy.SHARE_JITTER_UP}% a cada {plan['share_every_hours']}h"
            if plan["crew_cap"] is not None:
                text += f" até {plan['crew_cap']} de tripulação"
        return {"role": names.get(plan["role"], plan["role"]), "text": text}

    @classmethod
    def _piracy_display(cls, job):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 17:
            return {}
        _MISSION_LEVEL_LABELS = {
            1: "Nv 1 — 2min 30s", 3: "Nv 3 — 7min 30s", 5: "Nv 5 — 15min",
            7: "Nv 7 — 30min", 9: "Nv 9 — 1h", 11: "Nv 11 — 2h",
            13: "Nv 13 — 4h", 15: "Nv 15 — 8h", 17: "Nv 17 — 16h",
        }
        _CONVERT_MODE_LABELS = {
            "never": "Nunca converter", "all": "Converter tudo automaticamente",
            "percent": "Converter percentual do ganho", "threshold": "Converter por limite",
        }
        capture_points = inputs.get("last_capture_points")
        crew_points = inputs.get("last_crew_points")
        complete_crew_points = inputs.get("last_complete_crew_points")
        fortress_level = inputs.get("last_fortress_level")
        time_remaining = _to_int(inputs.get("last_time_remaining"), 0)
        schedule_by_time = bool(inputs.get("schedule_by_time"))
        day_level = _to_int(inputs.get("day_mission_level"), 7)
        night_level = _to_int(inputs.get("night_mission_level"), 13)
        day_start = _to_int(inputs.get("day_start_hour"), 8)
        day_end = _to_int(inputs.get("day_end_hour"), 22)
        convert_mode = str(inputs.get("convert_mode") or "never")
        highscore_entries = inputs.get("piracy_highscore_entries") if isinstance(inputs.get("piracy_highscore_entries"), list) else []
        highscore_self = inputs.get("piracy_highscore_self") if isinstance(inputs.get("piracy_highscore_self"), dict) else {}
        # N-170: what the job created, since when; N-171: when the ranking turns and the final phase
        now_ts = int(time.time())
        crew_created = _to_int(inputs.get("total_crew_converted"), 0)
        factor = _to_int(inputs.get("last_conversion_factor"), 10) or 10
        stats_since = _to_int(inputs.get("piracy_stats_since"), 0)
        since_days = max(1.0, (now_ts - stats_since) / 86400) if stats_since else 0
        complete = _to_int(complete_crew_points, 0)
        ranking_left = _to_int(inputs.get("piracy_highscore_time_left"), 0)
        ranking_read = _to_int(inputs.get("piracy_highscore_updated_at"), 0)
        ranking_left = max(0, ranking_left - (now_ts - ranking_read)) if ranking_left and ranking_read else 0
        final_hours = _to_int(inputs.get("final_phase_hours"), 72)
        final_in = max(0, ranking_left - final_hours * 3600) if ranking_left else 0
        return {
            "crew_created": crew_created,
            "points_spent": crew_created * factor,
            "stats_since": datetime.fromtimestamp(stats_since, tz=dt_timezone.utc) if stats_since else None,
            "crew_per_day": round(crew_created / since_days) if since_days else 0,
            "crew_created_pct": min(100, round(100 * crew_created / complete)) if complete else 0,
            "ranking_left": ranking_left,
            "ranking_left_human": _duration_human(ranking_left) if ranking_left else "",
            "ranking_ends_at": datetime.fromtimestamp(now_ts + ranking_left, tz=dt_timezone.utc) if ranking_left else None,
            "final_phase_enabled": bool(inputs.get("final_phase_enabled")),
            "final_phase_hours": final_hours,
            "final_phase_active": bool(inputs.get("piracy_final_phase_active")) or (bool(inputs.get("final_phase_enabled")) and ranking_left and not final_in),
            "final_phase_in_human": _duration_human(final_in) if final_in else "",
            "capture_points": capture_points,
            "crew_points": crew_points,
            "complete_crew_points": complete_crew_points,
            "fortress_level": fortress_level,
            "time_remaining": time_remaining,
            "time_remaining_human": _duration_human(time_remaining) if time_remaining > 0 else "",
            "in_mission": time_remaining > 0,
            "total_missions": _to_int(inputs.get("total_missions_started"), 0),
            "total_crew_converted": _to_int(inputs.get("total_crew_converted"), 0),
            "schedule_by_time": schedule_by_time,
            "day_level_label": _MISSION_LEVEL_LABELS.get(day_level, f"Nv {day_level}"),
            "night_level_label": _MISSION_LEVEL_LABELS.get(night_level, f"Nv {night_level}"),
            "day_hours": f"{day_start}h–{day_end}h",
            "night_hours": f"{day_end}h–{day_start}h",
            "mission_level_label": _MISSION_LEVEL_LABELS.get(
                _to_int(inputs.get("mission_level"), 7), f"Nv {inputs.get('mission_level', 7)}"
            ),
            "convert_mode_label": _CONVERT_MODE_LABELS.get(convert_mode, convert_mode),
            "plan": cls._piracy_plan(job),
            "convert_percent": _to_int(inputs.get("convert_percent"), 100),
            "convert_threshold": _to_int(inputs.get("convert_threshold"), 0),
            "enable_targeted_cycle": bool(inputs.get("enable_targeted_cycle")),
            "targeted_interval_days": _to_int(inputs.get("targeted_interval_days"), 7),
            "targeted_after_hour": _to_int(inputs.get("targeted_after_hour"), 16),
            "target_require_lower_total_score": bool(inputs.get("target_require_lower_total_score")),
            "target_require_lower_general_score": bool(inputs.get("target_require_lower_general_score")),
            "target_max_score_gap": _to_int(inputs.get("target_max_score_gap"), 5),
            "targeted_max_active_foundations": _to_int(inputs.get("targeted_max_active_foundations"), 1),
            "highscore_entries": highscore_entries[:10],
            "highscore_self": highscore_self,
            "highscore_time_left": _to_int(inputs.get("piracy_highscore_time_left"), 0),
            "highscore_updated_at": _to_int(inputs.get("piracy_highscore_updated_at"), 0),
            "has_state": capture_points is not None,
        }

    @staticmethod
    def _snapshot_current_levels(job):
        """Niveis atuais e ESTOQUE reais por cidade, do snapshot do jogo.
        Retorna {city_id: {"_pos": {pos: lvl}, "_bid": {bid: lvl}, "stock": {wood,wine,marble,glas,sulfur}}}.
        Usado para marcar concluidos e para prever o proximo como o runner (estoque ao vivo)."""
        out: dict[str, dict] = {}
        if not job.game_account_id:
            return out
        try:
            from apps.game.models import AccountSnapshot
            snap = AccountSnapshot.objects.filter(game_account_id=job.game_account_id).first()
            if not snap:
                return out
            for c in (snap.cities or []):
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                pos_map: dict[str, int] = {}
                bid_map: dict[str, int] = {}
                for b in c.get("buildings") or []:
                    if not isinstance(b, dict):
                        continue
                    bid = str(b.get("building") or "")
                    if not bid or bid == "empty":
                        continue
                    lvl = _to_int(b.get("level"), 0)
                    pos_map[str(b.get("position"))] = lvl
                    if lvl > bid_map.get(bid, -1):
                        bid_map[bid] = lvl
                # estoque atual (chaves iguais as dos itens de custo do display)
                stock = {
                    "wood": _to_int(c.get("wood"), 0),
                    "wine": _to_int(c.get("wine"), 0),
                    "marble": _to_int(c.get("marble"), 0),
                    "crystal": _to_int(c.get("crystal"), 0),
                    "sulfur": _to_int(c.get("sulfur"), 0),
                }
                out[cid] = {"_pos": pos_map, "_bid": bid_map, "stock": stock}
        except Exception:
            pass
        return out

    @classmethod
    def _resolve_city_name(cls, job, city_id) -> str:
        """Lookup city name in the game_account's snapshot."""
        if not city_id or not job.game_account_id:
            return ""
        try:
            from apps.game.models import AccountSnapshot
            snap = AccountSnapshot.objects.filter(game_account_id=job.game_account_id).first()
            if not snap:
                return ""
            for c in (snap.cities or []):
                if str(c.get("id")) == str(city_id):
                    return str(c.get("name") or "")
        except Exception:
            pass
        return ""

    @classmethod
    def _spy_display(cls, job):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 15:
            return {}

        _SPY_MISSIONS = {
            1:  "Enviar espião",
            3:  "Nível de pesquisa",
            5:  "Inspecionar armazém",
            6:  "Guarnição militar",
            7:  "Tropas e frotas",
            8:  "Chamar espião",
            10: "Observar comunicação",
            21: "Ver estado",
            23: "Produção militar",
            24: "Cargo na aliança",
            25: "Forma de governo",
            26: "Invenções",
            27: "Colônias",
        }
        _PHASE_LABELS = {
            "accumulating":      ("Acumulando",  "badge-warning"),
            "executing":         ("Executando",  "badge-info"),
            "recalling":         ("Chamando de volta", "badge-secondary"),
            "done":              ("Concluído",   "badge-success"),
            "infiltrating_only": ("Infiltrando", "badge-warning"),
        }

        recovery = inputs.get("__recovery") if isinstance(inputs.get("__recovery"), dict) else {}
        phase        = str(recovery.get("phase") or inputs.get("phase") or "accumulating")
        phase_label, phase_badge = _PHASE_LABELS.get(phase, (phase.capitalize(), "badge-secondary"))

        # Mission list
        raw_mid = inputs.get("mission_id") or "1"
        try:
            if isinstance(raw_mid, list):
                all_missions = [int(x) for x in raw_mid]
            else:
                all_missions = [int(x.strip()) for x in str(raw_mid).split(",") if x.strip()]
        except Exception:
            all_missions = [1]
        intel_missions = [m for m in all_missions if m not in (1, 8)]

        missions_done    = list(recovery.get("missions_done") or [])
        missions_pending = list(recovery.get("missions_pending") or intel_missions)
        mission_risks    = dict(recovery.get("mission_risks") or {})

        # Recovery state
        no_progress     = int(recovery.get("no_progress_cycles") or 0)
        last_stationed  = int(recovery.get("last_stationed") or 0)
        remaining_risk  = float(recovery.get("prev_remaining_risk") or 0)
        sent_total      = int(recovery.get("sent_total") or 0)
        arrival_at      = int(recovery.get("arrival_at") or 0)
        import time as _time
        import datetime as _dt
        from django.utils import timezone as _tz
        _now_ts = int(_time.time())
        arrival_in_s    = max(0, arrival_at - _now_ts) if arrival_at else 0
        recall_after    = bool(inputs.get("recall_after", True))

        # Absolute arrival datetime (local-aware) — used for tooltip / prediction label
        arrival_dt_str = ""
        if arrival_at:
            _arr_dt = _dt.datetime.fromtimestamp(arrival_at, tz=_dt.timezone.utc)
            try:
                _arr_local = _arr_dt.astimezone(_tz.get_current_timezone())
            except Exception:
                _arr_local = _arr_dt
            arrival_dt_str = _arr_local.strftime("%d/%m %H:%M")

        # ── Missão 1: Infiltração (sempre automática) ──────────────────────────
        if phase == "accumulating":
            # Spies still traveling OR being sent
            infil_status = "pending"
            infil_badge  = "badge-warning"
            infil_icon   = "bi-hourglass-split"
            infil_note   = (
                f"{sent_total} espião(ões) enviado(s) — chega em {_duration_human(arrival_in_s)}"
                f" ({arrival_dt_str})" if arrival_in_s > 0 and sent_total > 0
                else (f"{sent_total} espião(ões) enviado(s)" if sent_total > 0 else "aguardando envio")
            )
        else:
            infil_status = "done"
            infil_badge  = "badge-success"
            infil_icon   = "bi-check-circle-fill"
            infil_note   = f"{last_stationed} estacionado(s)" if last_stationed > 0 else ""

        infil_row = {
            "id":               1,
            "name":             "Infiltração",
            "status":           infil_status,
            "badge":            infil_badge,
            "icon":             infil_icon,
            "risk":             None,
            "is_infiltration":  True,
            "detail_note":      infil_note,
            "sent":             sent_total,
            "arrival_in_human": _duration_human(arrival_in_s) if arrival_in_s > 0 else "",
            "arrival_dt_str":   arrival_dt_str,
        }

        # ── Missões de inteligência ────────────────────────────────────────────
        mission_rows = [infil_row]
        for mid in intel_missions:
            if mid in missions_done:
                mstatus = "done"
                mbadge  = "badge-success"
                micon   = "bi-check-circle-fill"
            elif mid in missions_pending:
                mstatus = "pending"
                mbadge  = "badge-secondary"
                micon   = "bi-circle"
            else:
                mstatus = "skipped"
                mbadge  = "badge-danger"
                micon   = "bi-x-circle"
            risk_data = mission_risks.get(str(mid))
            mission_rows.append({
                "id":              mid,
                "name":            _SPY_MISSIONS.get(mid, f"Missão {mid}"),
                "status":          mstatus,
                "badge":           mbadge,
                "icon":            micon,
                "risk":            risk_data,
                "is_infiltration": False,
                "is_recall":       False,
                "detail_note":     "",
            })

        # ── Missão 8: Retirada (se recall_after=True) ─────────────────────────
        if recall_after:
            if phase == "done":
                rec_status = "done"
                rec_badge  = "badge-success"
                rec_icon   = "bi-check-circle-fill"
                rec_note   = "Espiões chamados de volta"
            elif phase == "recalling":
                rec_status = "pending"
                rec_badge  = "badge-warning"
                rec_icon   = "bi-hourglass-split"
                rec_note   = (
                    f"Em retorno — chega em {_duration_human(arrival_in_s)} ({arrival_dt_str})"
                    if arrival_in_s > 0
                    else "Em retorno"
                )
            else:
                rec_status = "pending"
                rec_badge  = "badge-secondary"
                rec_icon   = "bi-circle"
                rec_note   = "Aguardando conclusão das missões de inteligência"
            mission_rows.append({
                "id":              8,
                "name":            "Retirada",
                "status":          rec_status,
                "badge":           rec_badge,
                "icon":            rec_icon,
                "risk":            None,
                "is_infiltration": False,
                "is_recall":       True,
                "detail_note":     rec_note,
            })

        # ── ETA para execução das missões de inteligência ─────────────────────
        # Quando phase=="accumulating", as missões ainda não rodaram — arrival_at é quando vão rodar
        missions_eta_human = ""
        missions_eta_dt    = ""
        if phase == "accumulating" and arrival_in_s > 0:
            missions_eta_human = _duration_human(arrival_in_s)
            missions_eta_dt    = arrival_dt_str
        elif phase in ("executing", "recalling", "done") and job.scheduled_for:
            delta = job.scheduled_for - _tz.now()
            secs  = max(0, int(delta.total_seconds()))
            missions_eta_human = _duration_human(secs) if secs > 0 else ""

        # Next scheduled
        next_run_human  = ""
        if job.scheduled_for:
            delta = job.scheduled_for - _tz.now()
            secs  = max(0, int(delta.total_seconds()))
            if secs < 60:
                next_run_human = f"em {secs}s"
            elif secs < 3600:
                next_run_human = f"em {secs//60}min"
            else:
                next_run_human = f"em {secs//3600}h{(secs%3600)//60}min"

        return {
            "phase":              phase,
            "phase_label":        phase_label,
            "phase_badge":        phase_badge,
            "target_owner":       str(inputs.get("target_owner") or "—"),
            "target_owner_id":    str(inputs.get("target_owner_id") or ""),
            "target_owner_url":   (
                f"/intel/players/detail/?owner_id={inputs.get('target_owner_id')}"
                if inputs.get("target_owner_id") else ""
            ),
            "target_city_name":   str(inputs.get("target_city_name") or "—"),
            "target_city_id":     str(inputs.get("target_city_id") or "—"),
            "target_city_url":    (
                f"/intel/players/city/?city_id={inputs.get('target_city_id')}"
                if inputs.get("target_city_id") else ""
            ),
            "island_id":          str(inputs.get("island_id") or "—"),
            "source_city_id":     str(inputs.get("city_id") or "—"),
            "source_city_name":   cls._resolve_city_name(job, inputs.get("city_id")),
            "max_risk":           _to_int(inputs.get("max_detection_risk"), 35),
            "recall_after":       recall_after,
            "save_reports":       bool(inputs.get("save_reports", True)),
            "all_missions":       intel_missions,
            "mission_rows":       mission_rows,
            "missions_done":      missions_done,
            "missions_pending":   missions_pending,
            "done_count":         len(missions_done),
            "total_count":        len(intel_missions),
            "no_progress":        no_progress,
            "last_stationed":     last_stationed,
            "remaining_risk":     remaining_risk,
            "sent_total":         sent_total,
            "arrival_in_s":       arrival_in_s,
            "arrival_in_human":   _duration_human(arrival_in_s) if arrival_in_s > 0 else "",
            "arrival_dt_str":     arrival_dt_str,
            "missions_eta_human": missions_eta_human,
            "missions_eta_dt":    missions_eta_dt,
            "next_run_human":     next_run_human,
        }

    @classmethod
    def _abandon_colony_display(cls, job):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 821:
            return {}
        return {
            "city_id": str(inputs.get("city_id") or "").strip(),
            "city_name": str(inputs.get("city_name") or "").strip(),
            "phase": str(inputs.get("_phase") or "start").strip() or "start",
            "captcha_timeout_sec": _to_int(inputs.get("captcha_timeout_sec"), 120),
        }

    @staticmethod
    def _sort_steps_for_display(raw_steps):
        """Ordena as etapas do plano por prioridade de execucao (balanceado):
        o que da pra pagar agora, depois menor tempo+custo do PROXIMO nivel.
        Igual ao criterio do runner (smart). Usado so para exibir."""
        import math

        def _key(step):
            rows = step.get("level_rows") or []
            row0 = rows[0] if rows else {}
            base0 = _to_int(row0.get("base_seconds") or step.get("base_seconds"), 0)
            costs0 = row0.get("costs") or step.get("totals") or {}
            cost0 = sum(_to_int(v, 0) for v in costs0.values())
            missing0 = sum(_to_int(v, 0) for v in (step.get("missing") or {}).values())
            composite = base0 + math.log10(1 + max(0, cost0)) * 3600
            return (1 if missing0 > 0 else 0, composite)

        try:
            return sorted(raw_steps, key=_key)
        except Exception:
            return raw_steps

    _RES_KEYS = ("wood", "wine", "marble", "crystal", "sulfur")

    @classmethod
    def _simulate_execution_order(cls, city_steps, stock=None, strategy="eta_first", limit=80):
        """Simula a ORDEM REAL de execucao (intercalada) dos niveis pendentes de
        uma cidade REPLICANDO o criterio do runner: por estrategia, com o ESTOQUE
        ao vivo (o que da pra pagar agora vem primeiro), respeitando o cap da
        Prefeitura. O primeiro item = proxima obra que o agente vai pegar.

        Retorna {items:[{seq, building_name, building_icon, building_id, from_level,
        to_level, target_level, adjusted_duration, costs, is_current}], total, truncated}.
        """
        import math
        strategy = str(strategy or "eta_first").strip().lower()
        # estoque de trabalho (depleta a cada obra simulada)
        work = {k: _to_int((stock or {}).get(k), 0) for k in cls._RES_KEYS}

        queues = []
        townhall_level = None
        has_townhall = False
        for s in city_steps:
            bid = str(s.get("building_id") or "")
            rows = [lr for lr in (s.get("level_queue") or []) if not lr.get("is_done")]
            if not rows:
                continue
            queues.append({"step": s, "rows": rows, "ptr": 0, "bid": bid,
                           "sindex": _to_int(s.get("index"), 0)})
            if bid == "townHall":
                has_townhall = True
                townhall_level = _to_int(rows[0].get("from_level"), 0)
        if townhall_level is None:
            townhall_level = 10 ** 9
        exempt = {"warehouse", "dump"}

        def _cost_map(row):
            return {str(c.get("key")): _to_int(c.get("amount"), 0) for c in (row.get("costs") or [])}

        def _missing(cost_map):
            return sum(max(0, amt - work.get(k, 0)) for k, amt in cost_map.items())

        def _key(qrow):
            q, row = qrow
            cm = _cost_map(row)
            cost_sum = sum(cm.values())
            missing = _missing(cm)
            base = _to_int(row.get("base_seconds"), 0) or _to_int(row.get("adjusted_seconds"), 0)
            if strategy == "fifo":
                # ordem do plano: menor indice de step primeiro, depois nivel
                return (q["sindex"], _to_int(row.get("to_level"), 0))
            if strategy == "smart":
                composite = base + missing * 2 + math.log10(1 + max(0, cost_sum)) * 3600
                return (composite,)
            # eta_first: o que da pra pagar (missing), depois tempo, depois custo
            return (missing, base, cost_sum)

        active_key = None
        for s in city_steps:
            at = s.get("active_transition")
            if s.get("status") == "active" and at and at.get("to_level"):
                active_key = (str(s.get("building_id") or ""), int(at["to_level"]))
                break

        out = []
        guard = 0
        max_iter = sum(len(q["rows"]) for q in queues) + 5
        while len(out) < limit and guard < max_iter:
            guard += 1
            candidates = []
            for q in queues:
                if q["ptr"] >= len(q["rows"]):
                    continue
                row = q["rows"][q["ptr"]]
                allowed = (
                    not has_townhall
                    or q["bid"] == "townHall"
                    or q["bid"] in exempt
                    or _to_int(row.get("to_level"), 0) <= townhall_level
                )
                if allowed:
                    candidates.append((q, row))
            if not candidates:
                for q in queues:
                    if q["ptr"] < len(q["rows"]):
                        candidates.append((q, q["rows"][q["ptr"]]))
                if not candidates:
                    break
            q, row = min(candidates, key=_key)
            s = q["step"]
            bid = q["bid"]
            # score explicavel deste pick (com o estoque no momento)
            _cm = _cost_map(row)
            _cost_sum = sum(_cm.values())
            _miss = _missing(_cm)
            _base = _to_int(row.get("base_seconds"), 0) or _to_int(row.get("adjusted_seconds"), 0)
            _cost_pen = round(math.log10(1 + max(0, _cost_sum)) * 3600)
            if strategy == "smart":
                _score = round(_base + _miss * 2 + _cost_pen)
            elif strategy == "fifo":
                _score = q["sindex"]
            else:
                _score = round(_base + _cost_pen)  # indicativo (eta ordena: falta, tempo, custo)
            out.append({
                "seq": len(out) + 1,
                "building_name": s.get("building_name"),
                "building_icon": s.get("building_icon"),
                "building_id": bid,
                "city_name": s.get("city_name"),
                "from_level": row.get("from_level"),
                "to_level": row.get("to_level"),
                "target_level": s.get("target_level"),
                "adjusted_duration": row.get("adjusted_duration"),
                "costs": row.get("costs") or [],
                "is_current": active_key == (bid, int(_to_int(row.get("to_level"), 0))),
                "score": _score,
                "sc_base": _base,
                "sc_cost": _cost_sum,
                "sc_cost_pen": _cost_pen,
                "sc_missing": _miss,
            })
            # depleta estoque e sobe cap da prefeitura
            for k, amt in _cost_map(row).items():
                work[k] = max(0, work.get(k, 0) - amt)
            if bid == "townHall":
                townhall_level = _to_int(row.get("to_level"), townhall_level)
            q["ptr"] += 1

        total_pending = sum(len(q["rows"]) for q in queues)
        return {"items": out, "total": total_pending, "truncated": total_pending > len(out)}

    @classmethod
    def _construction_display(cls, job, *, logs=None):
        inputs = cls._parse_inputs(job)
        if int(job.action_code) != 1002:
            return {}

        raw_steps = inputs.get("construction_plan_steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            raw_steps = inputs.get("construction_plan_json")
        if not isinstance(raw_steps, list):
            raw_steps = []

        # Sempre exibir na ordem de execucao (balanceado tempo+custo), pela
        # economia do PROXIMO nivel de cada etapa — independe da ordem gravada,
        # entao planos antigos tambem aparecem corretos. Nao altera nada salvo.
        raw_steps = cls._sort_steps_for_display(raw_steps)

        # Niveis atuais reais (snapshot) para marcar concluidos com precisao —
        # nem sempre ha log de cada nivel; o estado do jogo e a fonte confiavel.
        current_levels = cls._snapshot_current_levels(job)

        summary = inputs.get("construction_summary") if isinstance(inputs.get("construction_summary"), dict) else {}
        logs = list(logs or [])

        # Step status from inputs
        skipped_indices = set(int(i) for i in (inputs.get("skipped_step_indices") or []) if str(i).isdigit())
        blocked_indices = set(int(i) for i in (inputs.get("blocked_step_indices") or []) if str(i).isdigit())

        # Parse ALL recent "Evolução:"/"Construção:" logs → {step_idx: (from_level, to_level)}
        # Use reversed so first match per idx = most recent for that step
        active_step_data: dict[int, dict] = {}
        for message in reversed(logs):
            if ("Evolução:" in message or "Construção:" in message
                    or "Evolucao:" in message or "Construcao:" in message):
                idx_m = re.search(r'#(\d+)\s+de\s+\d+', message)
                if idx_m:
                    idx = int(idx_m.group(1))
                    if idx not in active_step_data:
                        lv_m = re.search(r'Lv\s+(\d+)\s*[→>]\s*(\d+)', message)
                        active_step_data[idx] = {
                            "from_level": int(lv_m.group(1)) if lv_m else None,
                            "to_level": int(lv_m.group(2)) if lv_m else None,
                        }
        # Remove steps already marked as done or blocked
        for idx in skipped_indices | blocked_indices:
            active_step_data.pop(idx, None)

        city_groups = {}
        totals_by_resource = []
        reserved_by_resource = []
        missing_by_resource = []
        all_steps_flat: list[dict] = []

        for _pos, step in enumerate(raw_steps, start=1):
            # Usa o indice GRAVADO do step (o que o runner loga como "#N de M"),
            # nao a posicao apos ordenar para exibicao — senao os logs casam com
            # o step errado (ex: mostrar Mercado "em obra" sem nunca ter sido).
            idx = _to_int(step.get("index"), _pos)
            building_id = str(step.get("building_id") or step.get("building_type") or "").strip()
            building_info = get_building_info(building_id) if building_id else {}
            building_name = str(step.get("building_name") or building_info.get("name") or building_id or "?")
            building_icon = building_info.get("icon") or step.get("building_icon") or ""
            city_name = str(step.get("city_name") or step.get("city_id") or "?").strip()
            from_level = _to_int(step.get("from_level"), 0)
            target_level = _to_int(step.get("target_level"), 0)
            adjusted_seconds = _to_int(step.get("adjusted_seconds"), 0)
            base_seconds = _to_int(step.get("base_seconds"), 0)
            mode = str(step.get("mode") or "upgrade").strip().lower()
            preferred_position = str(step.get("preferred_position") or "").strip()

            resource_costs = []
            resource_reserved = []
            resource_missing = []
            totals_map = step.get("totals") or {}
            reserved_map = step.get("reserved_local") or {}
            missing_map = step.get("missing") or {}
            for key, (label, icon) in RESOURCE_ICON_MAP.items():
                lookup_key = "glas" if key == "crystal" else key
                total_amount = _to_int(totals_map.get(lookup_key), 0)
                reserved_amount = _to_int(reserved_map.get(lookup_key), 0)
                missing_amount = _to_int(missing_map.get(lookup_key), 0)
                if total_amount > 0:
                    resource_costs.append({"key": key, "label": label, "icon": icon, "amount": total_amount})
                if reserved_amount > 0:
                    resource_reserved.append({"key": key, "label": label, "icon": icon, "amount": reserved_amount})
                if missing_amount > 0:
                    resource_missing.append({"key": key, "label": label, "icon": icon, "amount": missing_amount})

            # Build per-level queue from level_rows (each row = one level transition)
            raw_level_rows = step.get("level_rows") or []
            level_queue = []
            for lr in raw_level_rows:
                lvl = _to_int(lr.get("level"), 0)
                if lvl <= 0:
                    continue
                lr_costs_raw = lr.get("costs") or {}
                lr_cost_items = []
                for key, (label, icon) in RESOURCE_ICON_MAP.items():
                    lk = "glas" if key == "crystal" else key
                    amt = _to_int(lr_costs_raw.get(lk), 0)
                    if amt > 0:
                        lr_cost_items.append({"key": key, "label": label, "icon": icon, "amount": amt})
                level_queue.append({
                    "from_level": lvl - 1,
                    "to_level": lvl,
                    "adjusted_duration": str(lr.get("adjusted_duration") or ""),
                    "adjusted_seconds": _to_int(lr.get("adjusted_seconds"), 0),
                    "base_seconds": _to_int(lr.get("base_seconds"), 0),
                    "is_current": False,
                    "is_done": False,       # marcado depois com base no active_transition
                    "is_waiting": True,
                    "costs": lr_cost_items,
                })
            # Ordena por to_level pra garantir sequência correta
            level_queue.sort(key=lambda r: r.get("to_level", 0))
            has_level_queue = len(level_queue) > 1
            last_to_level = level_queue[-1]["to_level"] if level_queue else target_level

            # Nivel atual REAL desta obra (snapshot): por posicao, senao por edificio.
            _cid = str(step.get("city_id") or "")
            _pos_key = str(step.get("building_position") or step.get("preferred_position") or "").strip()
            _cl = current_levels.get(_cid) or {}
            snapshot_level = None
            if _pos_key and _pos_key in (_cl.get("_pos") or {}):
                snapshot_level = _cl["_pos"][_pos_key]
            elif building_id and building_id in (_cl.get("_bid") or {}):
                snapshot_level = _cl["_bid"][building_id]

            # Marca como concluidos todos os niveis ja atingidos no jogo.
            if snapshot_level is not None:
                for lrow in level_queue:
                    if _to_int(lrow.get("to_level"), 0) <= snapshot_level:
                        lrow["is_done"] = True
                        lrow["is_waiting"] = False
                        lrow["is_current"] = False

            # Determine step status
            if idx in skipped_indices or (snapshot_level is not None and target_level > 0 and snapshot_level >= target_level):
                step_status = "done"
            elif idx in blocked_indices:
                step_status = "blocked"
            elif idx in active_step_data:
                step_status = "active"
            else:
                step_status = "waiting"

            # Duration for active transition (specific level row), not total step
            active_trans = active_step_data.get(idx)
            active_duration_human = ""
            active_resources: list[dict] = []
            if active_trans and active_trans.get("to_level"):
                to_lv = active_trans["to_level"]
                for lrow in level_queue:
                    if lrow["to_level"] == to_lv:
                        active_duration_human = str(lrow.get("adjusted_duration") or "")
                        break
                for lr in raw_level_rows:
                    if _to_int(lr.get("level"), 0) == to_lv:
                        lr_costs = lr.get("costs") or {}
                        for key, (label, icon) in RESOURCE_ICON_MAP.items():
                            lk = "glas" if key == "crystal" else key
                            amt = _to_int(lr_costs.get(lk), 0)
                            if amt > 0:
                                active_resources.append({"key": key, "label": label, "icon": icon, "amount": amt})
                        break

            # Marca is_done/is_current/is_waiting em cada level_row do queue.
            # Step "done" (skipped): todos rows = done.
            # Step "active": rows com to_level < active.to_level = done; == = current; > = waiting.
            # Step "waiting": todos rows = waiting.
            # Step "blocked": todos rows = waiting (blocked).
            if step_status == "done":
                for lrow in level_queue:
                    lrow["is_done"] = True
                    lrow["is_waiting"] = False
                    lrow["is_current"] = False
            elif step_status == "active" and active_trans and active_trans.get("to_level"):
                curr_to = int(active_trans["to_level"])
                for lrow in level_queue:
                    to_l = int(lrow.get("to_level") or 0)
                    if to_l < curr_to:
                        lrow["is_done"] = True
                        lrow["is_waiting"] = False
                        lrow["is_current"] = False
                    elif to_l == curr_to:
                        lrow["is_current"] = True
                        lrow["is_done"] = False
                        lrow["is_waiting"] = False
                    else:
                        lrow["is_current"] = False
                        lrow["is_done"] = False
                        lrow["is_waiting"] = True

            # Contadores + ETA restante deste step
            step_levels_total = len(level_queue)
            step_levels_done = sum(1 for lr in level_queue if lr.get("is_done"))
            step_eta_remaining_seconds = sum(
                int(lr.get("adjusted_seconds") or 0)
                for lr in level_queue
                if not lr.get("is_done")
            )

            level_label = (f"Lv {from_level} → {target_level}" if from_level > 0
                           else f"Novo → Lv {target_level}")
            # Next transition = primeiro nivel AINDA NAO concluido (o que sera
            # construido em seguida) — pula os ja feitos (snapshot/logs).
            next_transition: dict | None = None
            next_duration_human = ""
            next_resources: list[dict] = []
            first_row = next((lr for lr in level_queue if not lr.get("is_done")), None)
            if first_row is not None:
                next_transition = {"from_level": first_row["from_level"], "to_level": first_row["to_level"]}
                next_duration_human = str(first_row.get("adjusted_duration") or "")
                for c in first_row.get("costs") or []:
                    next_resources.append(dict(c))

            step_display = {
                "index": idx,
                "city_name": city_name,
                "building_name": building_name,
                "building_icon": building_icon,
                "building_id": building_id,
                "mode_label": "Construir novo" if mode == "new" else "Evoluir",
                "level_label": level_label,
                "level_range_label": f"Lv {from_level} → {last_to_level} ({len(level_queue)} níveis)" if has_level_queue else "",
                "slot_label": f"Slot {preferred_position}" if preferred_position else "",
                "adjusted_human": _duration_human(adjusted_seconds),
                "active_duration_human": active_duration_human,
                "base_human": _duration_human(base_seconds),
                "resource_costs": resource_costs,
                "resource_reserved": resource_reserved,
                "resource_missing": resource_missing,
                "has_shortfall": any(item["amount"] > 0 for item in resource_missing),
                "level_queue": level_queue,
                "has_level_queue": has_level_queue,
                "levels_total": step_levels_total,
                "levels_done": step_levels_done,
                "levels_progress_pct": int(round(100 * step_levels_done / step_levels_total)) if step_levels_total else 0,
                "eta_remaining_seconds": step_eta_remaining_seconds,
                "eta_remaining_human": _duration_human(step_eta_remaining_seconds),
                "status": step_status,
                "active_transition": active_trans,
                "active_resources": active_resources,
                "active_duration_human": active_duration_human,
                "next_transition": next_transition,
                "next_duration_human": next_duration_human,
                "next_resources": next_resources,
                "next_level_label": (
                    f"Lv {next_transition['from_level']} → {next_transition['to_level']}"
                    if next_transition else level_label
                ),
                "target_level": target_level,
            }
            city_groups.setdefault(city_name, []).append(step_display)
            all_steps_flat.append(step_display)

        # Also detect active from "X em obra: Building Lv Y→Z" logs (cities already building)
        # These don't have #N index so match by city_name + building_name
        em_obra_re = re.compile(
            r'^(.+?)\s+em\s+obra:\s+(.+?)\s+Lv\s+(\d+)\s*[→>]\s*(\d+)',
            re.IGNORECASE,
        )
        # Build lookup: (city_name_lower, building_name_lower) → step
        step_lookup: dict[tuple[str, str], dict] = {}
        for s in all_steps_flat:
            key = (s["city_name"].strip().lower(), s["building_name"].strip().lower())
            if key not in step_lookup:
                step_lookup[key] = s
        for message in reversed(logs):
            m_eo = em_obra_re.match(message)
            if not m_eo:
                continue
            city_log = m_eo.group(1).strip().lower()
            bld_log = m_eo.group(2).strip().lower()
            from_lv = int(m_eo.group(3))
            to_lv = int(m_eo.group(4))
            # Try exact match first, then partial
            matched = step_lookup.get((city_log, bld_log))
            if matched is None:
                for (c, b), s in step_lookup.items():
                    if c == city_log and (bld_log in b or b in bld_log):
                        matched = s
                        break
            if matched and matched["index"] not in active_step_data and matched["status"] == "waiting":
                active_step_data[matched["index"]] = {"from_level": from_lv, "to_level": to_lv}
                matched["status"] = "active"
                matched["active_transition"] = active_step_data[matched["index"]]
                for lrow in matched.get("level_queue") or []:
                    if lrow["to_level"] == to_lv:
                        matched["active_duration_human"] = str(lrow.get("adjusted_duration") or "")
                        matched["active_resources"] = lrow.get("costs") or []
                        break
                # Re-marca is_done/is_current no queue deste step
                curr_to = int(to_lv)
                for lrow in matched.get("level_queue") or []:
                    to_l = int(lrow.get("to_level") or 0)
                    if to_l < curr_to:
                        lrow["is_done"] = True
                        lrow["is_waiting"] = False
                        lrow["is_current"] = False
                    elif to_l == curr_to:
                        lrow["is_current"] = True
                        lrow["is_done"] = False
                        lrow["is_waiting"] = False
                    else:
                        lrow["is_current"] = False
                        lrow["is_done"] = False
                        lrow["is_waiting"] = True
                # Recalcula progresso
                total_lv = len(matched.get("level_queue") or [])
                done_lv = sum(1 for lr in (matched.get("level_queue") or []) if lr.get("is_done"))
                remaining_secs = sum(
                    int(lr.get("adjusted_seconds") or 0)
                    for lr in (matched.get("level_queue") or [])
                    if not lr.get("is_done")
                )
                matched["levels_total"] = total_lv
                matched["levels_done"] = done_lv
                matched["levels_progress_pct"] = int(round(100 * done_lv / total_lv)) if total_lv else 0
                matched["eta_remaining_seconds"] = remaining_secs
                matched["eta_remaining_human"] = _duration_human(remaining_secs)

        # Compute totals: plan total and remaining (non-done steps only)
        plan_totals: dict[str, int] = {}
        remaining_totals: dict[str, int] = {}
        for _pos2, step in enumerate(raw_steps, start=1):
            i = _to_int(step.get("index"), _pos2)
            step_totals = step.get("totals") or {}
            for key in RESOURCE_ICON_MAP:
                lookup_key = "glas" if key == "crystal" else key
                amt = _to_int(step_totals.get(lookup_key), 0)
                plan_totals[key] = plan_totals.get(key, 0) + amt
                if i not in skipped_indices:
                    remaining_totals[key] = remaining_totals.get(key, 0) + amt

        # Compute spent from completed level_rows per step
        # done steps: all rows spent; active steps: rows with to_level < current active to_level
        spent_level_totals: dict[str, int] = {}
        for s in all_steps_flat:
            lq = s.get("level_queue") or []
            if s["status"] == "done":
                for lrow in lq:
                    for item in (lrow.get("costs") or []):
                        spent_level_totals[item["key"]] = spent_level_totals.get(item["key"], 0) + item["amount"]
            elif s["status"] == "active":
                at = s.get("active_transition") or {}
                curr_to = at.get("to_level")
                if curr_to:
                    for lrow in lq:
                        if lrow["to_level"] < curr_to:
                            for item in (lrow.get("costs") or []):
                                spent_level_totals[item["key"]] = spent_level_totals.get(item["key"], 0) + item["amount"]

        spent_by_resource = []
        for key, (label, icon) in RESOURCE_ICON_MAP.items():
            lookup_key = "glas" if key == "crystal" else key
            total_amount = plan_totals.get(key, 0)
            remaining = remaining_totals.get(key, 0)
            spent_amount = spent_level_totals.get(key, 0)
            reserved_amount = _to_int((summary.get("reserved_local") or {}).get(lookup_key), 0)
            missing_amount = _to_int((summary.get("missing") or {}).get(lookup_key), 0)
            if total_amount > 0:
                totals_by_resource.append({"key": key, "label": label, "icon": icon, "amount": total_amount})
            if reserved_amount > 0:
                reserved_by_resource.append({"key": key, "label": label, "icon": icon, "amount": reserved_amount})
            if missing_amount > 0:
                missing_by_resource.append({"key": key, "label": label, "icon": icon, "amount": missing_amount})
            if total_amount > 0:
                spent_by_resource.append({"key": key, "label": label, "icon": icon, "amount": spent_amount, "remaining": remaining})

        current_message = ""
        blocker_message = ""
        for message in reversed(logs):
            if not current_message and (
                "Evolução:" in message or "Construção:" in message
                or "Evolucao:" in message or "Construcao:" in message
                or "Evolucao iniciada:" in message or "Construcao iniciada:" in message
            ):
                current_message = message
            lowered = message.lower()
            if not blocker_message and (
                "falta" in lowered
                or "aguardando recursos" in lowered
                or "sem recurso" in lowered
                or "nao foi possivel" in lowered
                or "obra em andamento" in lowered
                or "bloqueada" in lowered
            ):
                blocker_message = message
            if current_message and blocker_message:
                break

        plan_strategy = str(inputs.get("queue_strategy") or "eta_first")
        city_cards = []
        for city_name_key, city_steps in city_groups.items():
            _cid_city = str((city_steps[0].get("city_id") if city_steps else "") or "")
            city_stock = (current_levels.get(_cid_city) or {}).get("stock") or {}
            city_exec_order = cls._simulate_execution_order(city_steps, city_stock, plan_strategy)
            city_active = next((s for s in city_steps if s["status"] == "active"), None)
            # Proxima na fila = primeiro item da ordem simulada que NAO e o que ja
            # esta em obra — mesmo criterio do runner (estoque ao vivo + estrategia).
            nxt_item = next((it for it in city_exec_order["items"] if not it.get("is_current")), None)
            if nxt_item is not None:
                city_next = {
                    "city_name": city_name_key,
                    "building_name": nxt_item.get("building_name"),
                    "building_icon": nxt_item.get("building_icon"),
                    "building_id": nxt_item.get("building_id"),
                    "next_transition": {"from_level": nxt_item.get("from_level"), "to_level": nxt_item.get("to_level")},
                    "next_level_label": f"Lv {nxt_item.get('from_level')} → {nxt_item.get('to_level')}",
                    "target_level": nxt_item.get("target_level"),
                    "next_duration_human": nxt_item.get("adjusted_duration"),
                    "next_resources": nxt_item.get("costs") or [],
                    "level_label": f"Lv {nxt_item.get('from_level')} → {nxt_item.get('to_level')}",
                }
            else:
                city_next = None

            # Agregado: soma dos níveis feitos vs total (todos steps)
            city_levels_total = sum(int(s.get("levels_total") or 0) for s in city_steps)
            city_levels_done = sum(int(s.get("levels_done") or 0) for s in city_steps)
            city_eta_remaining = sum(int(s.get("eta_remaining_seconds") or 0) for s in city_steps)

            city_cards.append({
                "city_name": city_name_key,
                "step_count": len(city_steps),
                "done_count": sum(1 for s in city_steps if s["status"] == "done"),
                "shortfall_count": sum(1 for s in city_steps if s["has_shortfall"] and s["status"] not in ("done",)),
                "active_step": city_active,
                "next_step": city_next,
                "open_by_default": bool(city_active),
                "steps": city_steps,
                "execution_order": city_exec_order,
                "levels_total": city_levels_total,
                "levels_done": city_levels_done,
                "levels_progress_pct": int(round(100 * city_levels_done / city_levels_total)) if city_levels_total else 0,
                "eta_remaining_seconds": city_eta_remaining,
                "eta_remaining_human": _duration_human(city_eta_remaining),
            })
        city_cards.sort(key=lambda item: item["city_name"].lower())

        active_steps = [s for s in all_steps_flat if s["status"] == "active"]
        # next_steps: one per city — first waiting step (after active if any)
        next_steps = [c["next_step"] for c in city_cards if c["next_step"]]
        done_count = sum(1 for s in all_steps_flat if s["status"] == "done")

        # Progresso global (soma de todos os níveis feitos vs total do plano)
        total_levels_all = sum(int(c.get("levels_total") or 0) for c in city_cards)
        total_levels_done = sum(int(c.get("levels_done") or 0) for c in city_cards)
        total_eta_remaining = sum(int(c.get("eta_remaining_seconds") or 0) for c in city_cards)

        return {
            "step_count": len(all_steps_flat),
            "done_count": done_count,
            "city_count": len(city_cards),
            "levels_total_all": total_levels_all,
            "levels_done_all": total_levels_done,
            "levels_progress_pct_all": int(round(100 * total_levels_done / total_levels_all)) if total_levels_all else 0,
            "eta_remaining_all_seconds": total_eta_remaining,
            "eta_remaining_all_human": _duration_human(total_eta_remaining),
            "queue_strategy": str(inputs.get("queue_strategy") or "eta_first"),
            "queue_strategy_label": CONSTRUCTION_QUEUE_STRATEGY_META.get(str(inputs.get("queue_strategy") or "eta_first"), "Ordem do plano"),
            "auto_transport": cls._bool_label(inputs.get("auto_transport", True)),
            "city_cards": city_cards,
            "all_steps": all_steps_flat,
            "active_steps": active_steps,
            "next_steps": next_steps,
            "totals_by_resource": totals_by_resource,
            "reserved_by_resource": reserved_by_resource,
            "missing_by_resource": missing_by_resource,
            "spent_by_resource": spent_by_resource,
            "has_progress": bool(totals_by_resource),
            "base_human": _duration_human(summary.get("base_seconds")),
            "adjusted_human": _duration_human(summary.get("adjusted_seconds")),
            "current_message": current_message,
            "blocker_message": blocker_message,
        }


class WorldSpyCampaignPanelView(LoginRequiredMixin, View):
    """GET /jobs/<pk>/campaign-panel/ — the campaign card of a world spy job, asked for after the page opens: a
    campaign has tens of thousands of jobs and counting them took the page past the gateway's time limit."""

    def get(self, request, pk):
        from apps.espionage.services.campaign import campaign_summary

        job = get_object_or_404(Job, pk=pk)
        summary = campaign_summary(job)
        if summary is None:
            return HttpResponse("")
        return render(request, "jobs/partials/world_spy_campaign.html", {"world_spy_campaign": summary, "object": job})


def _safe_json(text) -> dict:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class JobDetailView(LoginRequiredMixin, DetailView):
    model = Job
    template_name = "jobs/job_detail.html"
    context_object_name = "object"

    def get_queryset(self):
        return super().get_queryset().select_related("account", "node", "profile", "workflow", "workflow_run")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        logs_qs = self.object.logs.all()
        child_jobs = list(Job.objects.filter(source_job_id=self.object.pk).order_by("-created_at"))
        context["logs"] = logs_qs
        context.update(_job_log_context(self.object))
        action_info = ACTION_CATALOG.get(self.object.action_code)
        context["action_name"] = action_info["name"] if action_info else None
        # N-13: pode editar parametros se acao recorrente e existe um job ativo na
        # cadeia (o loop pode ter reagendado; edita-se sempre o ciclo ativo).
        can_edit = False
        if action_info and action_info.get("recurring"):
            if self.object.status in ("queued", "running", "scheduled"):
                can_edit = True
            else:
                from .create import JobSubmitView
                can_edit = JobSubmitView._find_active_chain_job(self.object) is not None
        context["can_edit_params"] = can_edit

        # Workflow context for breadcrumb and sidebar
        job_workflow = self.object.workflow
        if job_workflow is None and self.object.root_job_id:
            job_workflow = Workflow.objects.filter(root_job_id=self.object.root_job_id).first()
        if job_workflow is None and self.object.root_job_id is None:
            job_workflow = Workflow.objects.filter(root_job_id=self.object.pk).first()
        context["job_workflow"] = job_workflow
        if job_workflow:
            inputs_wf = WorkflowListView._parse_workflow_json(job_workflow.config_json)
            context["job_workflow_title"] = WorkflowListView._workflow_title(job_workflow, inputs_wf)
            context["job_workflow_status_label"] = dict(Workflow.STATUS_CHOICES).get(job_workflow.status, job_workflow.status)
        context["job_workflow_run"] = self.object.workflow_run

        context["source_job"] = (
            Job.objects.filter(pk=self.object.source_job_id).first()
            if self.object.source_job_id
            else None
        )
        context["child_jobs"] = child_jobs
        context["resource_items"] = JobListView._resource_items(self.object)
        context["transport_route"] = JobListView._city_label(self.object)
        try:
            inputs = json.loads(self.object.inputs_json or "{}")
        except Exception:
            inputs = {}
        context["inputs"] = inputs
        context["inputs_json_pretty"] = json.dumps(inputs, ensure_ascii=False, indent=2, sort_keys=True)
        context["is_transport_job"] = int(self.object.action_code) == 2
        context["transport_display"] = JobListView._transport_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["donation_display"] = JobListView._donation_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["shrine_display"] = JobListView._shrine_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["daily_login_display"] = JobListView._daily_login_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["attack_alert_display"] = JobListView._attack_alert_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["research_display"] = JobListView._research_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["experiment_display"] = JobListView._experiment_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["scientists_display"] = JobListView._scientists_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["miracle_display"] = JobListView._miracle_display(
            self.object,
            child_jobs=child_jobs,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        context["construction_display"] = JobListView._construction_display(
            self.object,
            logs=list(logs_qs.values_list("message", flat=True)),
        )
        if int(self.object.action_code) in (1002, 812):
            # N-350: what the plan bought from other players (the purchase job shows its own order)
            from apps.market.models import PublicMarketOrder
            from apps.market.public_buy import orders_for_plan

            if int(self.object.action_code) == 1002:
                plan_orders = orders_for_plan(self.object)
                context["public_orders"], context["public_searches"] = plan_orders["orders"], plan_orders["searches"]
            else:   # every run of the 812 shows its order
                context["public_orders"] = list(PublicMarketOrder.objects.filter(
                    pk=_safe_json(self.object.inputs_json).get("public_order_id") or None,
                ).prefetch_related("purchases"))
        context["piracy_display"] = JobListView._piracy_display(self.object)
        context["abandon_colony_display"] = JobListView._abandon_colony_display(self.object)
        context["barbarians_display"] = JobListView._barbarians_display(self.object)
        context["spy_display"] = JobListView._spy_display(self.object)
        context["world_spy_campaign_lazy"] = int(self.object.action_code) == 16   # N-150: loaded after the page opens
        context["train_display"] = JobListView._train_display(self.object)
        context["workshop_display"] = JobListView._workshop_display(self.object)
        context["station_display"] = JobListView._station_display(self.object)
        context["construction_plan"] = inputs.get("construction_plan_json") if isinstance(inputs.get("construction_plan_json"), list) else []
        context["construction_summary"] = inputs.get("construction_summary") if isinstance(inputs.get("construction_summary"), dict) else {}
        context["construction_reservations"] = self.object.construction_reservations.filter(status="active")
        context["progress"] = _parse_json_object(self.object.progress_json or "{}")
        context["can_execute_now"] = _can_execute_now(self.object)
        context["can_retry"] = _can_retry(self.object)
        context["can_restart"] = _can_restart(self.object)
        context["is_stuck"] = _is_stuck(self.object)
        return context


class JobLogsPartialView(LoginRequiredMixin, View):
    """HTMX partial: returns only the logs div for polling."""

    def get(self, request, pk):
        from django.template.loader import render_to_string

        job = get_object_or_404(Job, pk=pk)
        html = render_to_string(
            "jobs/partials/job_logs.html",
            {"object": job, **_job_log_context(job)},
            request=request,
        )
        return HttpResponse(html)


class JobChainHistoryPartialView(LoginRequiredMixin, View):
    """HTMX partial: returns chain history rows only when expanded."""

    def get(self, request, pk):
        from django.template.loader import render_to_string

        root_job = get_object_or_404(
            Job.objects.select_related("account", "game_account", "node"),
            pk=pk,
        )
        child_jobs = list(
            Job.objects.filter(root_job_id=root_job.pk)
            .select_related("account", "game_account", "node")
            .order_by("-created_at")
        )
        html = render_to_string(
            "jobs/partials/job_chain_history.html",
            {
                "root_job": root_job,
                "child_jobs": child_jobs,
                "child_count": len(child_jobs),
            },
            request=request,
        )
        return HttpResponse(html)


class JobCancelView(LoginRequiredMixin, View):
    def post(self, request, pk):
        job = get_object_or_404(Job, pk=pk)
        now = timezone.now()
        chain_qs = _chain_jobs_qs(job)
        chain_qs.filter(status__in=("queued", "running", "scheduled")).update(
            status="cancelled",
            finished_at=now,
            updated_at=now,
            lease_expires_at=None,
        )
        _cancel_active_construction_reservations_for_jobs(chain_qs)
        from apps.audit.services import record
        from apps.audit.signals import label

        record("job.cancelled", target=job, target_label=label(job))
        return redirect("jobs:job-detail", pk=job.pk)


class JobRunNowView(LoginRequiredMixin, View):
    def post(self, request, pk):
        job = get_object_or_404(Job, pk=pk)
        if not _can_execute_now(job):
            return redirect("jobs:job-detail", pk=job.pk)

        with transaction.atomic():
            locked = Job.objects.select_for_update().get(pk=job.pk)
            if not _can_execute_now(locked):
                return redirect("jobs:job-detail", pk=locked.pk)

            locked.status = "cancelled"
            locked.finished_at = timezone.now()
            locked.exit_code = 97
            locked.save(update_fields=["status", "finished_at", "exit_code", "updated_at"])

            immediate_job = create_job_with_workflow(
                account=locked.account,
                game_account=locked.game_account,
                node=locked.node,
                profile=locked.profile,
                action_code=locked.action_code,
                inputs=locked.inputs_json,
                timeout_sec=locked.timeout_sec,
                source_job=locked,
                status="queued",
                start_new_run=True,
                trigger_type="manual_run_now",
            )

            JobLog.objects.create(
                job=locked,
                level="info",
                message=f"Agendamento ignorado manualmente; novo job imediato criado: {immediate_job.pk}",
            )

            transaction.on_commit(lambda: dispatch_job(immediate_job, eta=None))

        next_url = request.POST.get("next", "").strip()
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect("jobs:job-detail", pk=immediate_job.pk)


class JobUnstuckView(LoginRequiredMixin, View):
    """Destrava job travado: cancela execucao atual e reagenda em N minutos."""

    def post(self, request, pk):
        job = get_object_or_404(Job, pk=pk)
        if not _is_stuck(job):
            return redirect("jobs:job-detail", pk=job.pk)

        try:
            delay_minutes = int(request.POST.get("delay_minutes", "5"))
        except (TypeError, ValueError):
            delay_minutes = 5
        delay_minutes = max(1, min(1440, delay_minutes))
        eta = timezone.now() + timedelta(minutes=delay_minutes)

        with transaction.atomic():
            locked = Job.objects.select_for_update().get(pk=job.pk)
            if not _is_stuck(locked):
                return redirect("jobs:job-detail", pk=locked.pk)

            now = timezone.now()
            locked.status = "cancelled"
            locked.finished_at = now
            locked.exit_code = 98
            locked.lease_expires_at = None
            locked.save(update_fields=["status", "finished_at", "exit_code", "lease_expires_at", "updated_at"])

            _cancel_active_construction_reservations_for_jobs(Job.objects.filter(pk=locked.pk))

            rescheduled = create_job_with_workflow(
                account=locked.account,
                game_account=locked.game_account,
                node=locked.node,
                profile=locked.profile,
                action_code=locked.action_code,
                inputs=locked.inputs_json,
                timeout_sec=locked.timeout_sec,
                source_job=locked,
                status="scheduled",
                scheduled_for=eta,
                start_new_run=False,
                trigger_type="manual_unstuck",
            )

            JobLog.objects.create(
                job=locked,
                level="warn",
                message=f"Job destravado manualmente. Cancelado e reagendado em {delay_minutes} min (novo job {rescheduled.pk}).",
            )

            transaction.on_commit(lambda: dispatch_job(rescheduled, eta=eta))

        next_url = request.POST.get("next", "").strip()
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect("jobs:job-detail", pk=rescheduled.pk)


class JobRetryView(LoginRequiredMixin, View):
    def post(self, request, pk):
        job = get_object_or_404(Job, pk=pk)
        if not _can_retry(job):
            return redirect("jobs:job-detail", pk=job.pk)

        with transaction.atomic():
            locked = Job.objects.select_for_update().get(pk=job.pk)
            if not _can_retry(locked):
                return redirect("jobs:job-detail", pk=locked.pk)

            immediate_job = create_job_with_workflow(
                account=locked.account,
                game_account=locked.game_account,
                node=locked.node,
                profile=locked.profile,
                action_code=locked.action_code,
                inputs=locked.inputs_json,
                timeout_sec=locked.timeout_sec,
                source_job=locked,
                status="queued",
                start_new_run=True,
                trigger_type="manual_retry",
            )

            JobLog.objects.create(
                job=locked,
                level="info",
                message=f"Retry manual solicitado; novo job imediato criado: {immediate_job.pk}",
            )

            transaction.on_commit(lambda: dispatch_job(immediate_job, eta=None))

        next_url = request.POST.get("next", "").strip()
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect("jobs:job-detail", pk=immediate_job.pk)


class JobRestartView(LoginRequiredMixin, View):
    """Recomecar: recria job cancelado/concluido com os mesmos inputs e executa."""

    def post(self, request, pk):
        job = get_object_or_404(Job, pk=pk)
        if not _can_restart(job):
            return redirect("jobs:job-detail", pk=job.pk)

        with transaction.atomic():
            locked = Job.objects.select_for_update().get(pk=job.pk)
            if not _can_restart(locked):
                return redirect("jobs:job-detail", pk=locked.pk)

            restarted = create_job_with_workflow(
                account=locked.account,
                game_account=locked.game_account,
                node=locked.node,
                profile=locked.profile,
                action_code=locked.action_code,
                inputs=locked.inputs_json,
                timeout_sec=locked.timeout_sec,
                source_job=locked,
                status="queued",
                start_new_run=True,
                trigger_type="manual_restart",
            )

            JobLog.objects.create(
                job=locked,
                level="info",
                message=f"Recomecar solicitado; novo job criado: {restarted.pk}",
            )

            transaction.on_commit(lambda: dispatch_job(restarted, eta=None))

        next_url = request.POST.get("next", "").strip()
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect("jobs:job-detail", pk=restarted.pk)


class JobBulkDeleteView(LoginRequiredMixin, View):
    """Delete selected jobs or all jobs via HTMX."""

    def post(self, request):
        delete_all = request.POST.get("delete_all") == "true"
        delete_filtered = request.POST.get("delete_filtered") == "true"
        job_ids = request.POST.getlist("job_ids")

        if delete_all:
            queryset = Job.objects.all()
        elif delete_filtered:
            filterset = JobFilter(request.POST, queryset=Job.objects.all())
            queryset = filterset.qs if filterset.is_valid() else Job.objects.none()
        elif job_ids:
            queryset = Job.objects.filter(pk__in=job_ids)
        else:
            return self._toast("Nenhum job selecionado.", "error")

        # N-201: in small batches off the request (all at once loaded everything into memory and ran past the page)
        from apps.jobs.services import bulk_delete

        ids = list(queryset.values_list("pk", flat=True))
        if not ids:
            return self._toast("Nenhum job para excluir.", "info")
        outcome = bulk_delete.start(request.user.pk, job_ids=ids)
        verb = "Somados à exclusão em andamento" if outcome == "queued" else "Excluindo"
        return self._toast(f"{verb}: {len(ids)} job(s).", "success")

    @staticmethod
    def _toast(message: str, toast_type: str = "info") -> HttpResponse:
        trigger = json.dumps({
            "toast": {"type": toast_type, "message": message},
            "jobsDeleted": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class WorkflowListView(FilterSortListView):
    model = Workflow
    filterset_class = WorkflowFilter
    template_name = "jobs/workflow_list.html"
    partial_template_name = "jobs/partials/workflow_table.html"
    paginate_by = 100
    ordering_fields = ["status", "updated_at", "last_event_at", "next_scheduled_for", "created_at"]
    default_ordering = ["-updated_at"]

    # N-88: how the queue is organised. Both choices are remembered per user session.
    PER_PAGE_OPTIONS = (50, 100, 200)
    PER_PAGE_ALL = 1000          # what "Todos" means; a hard ceiling for one page
    GROUP_MODES = (
        ("menu", "Menu > Ação"),
        ("account", "Conta > Menu"),
        # N-92: no headers or sub-groups, but still a light divider per menu (as the queue was
        # before N-88). The key stays "none" so a saved preference keeps working.
        ("none", "Simples"),
    )
    PREFS_SESSION_KEY = "workflow_queue_prefs"

    def _queue_prefs(self) -> dict:
        """{"group", "per_page"} from the request, falling back to what the user chose last."""
        cached = getattr(self, "_queue_prefs_cache", None)
        if cached is not None:
            return cached
        session = getattr(self.request, "session", None)
        saved = (session.get(self.PREFS_SESSION_KEY) if session is not None else None) or {}
        group = self.request.GET.get("group") or saved.get("group") or "menu"
        if group not in dict(self.GROUP_MODES):
            group = "menu"
        raw = self.request.GET.get("per_page") or saved.get("per_page") or self.paginate_by
        if str(raw) == "all":
            per_page = "all"
        else:
            try:
                per_page = max(5, min(self.PER_PAGE_ALL, int(raw)))
            except (ValueError, TypeError):
                per_page = self.paginate_by
        prefs = {"group": group, "per_page": per_page}
        if session is not None and prefs != saved:
            session[self.PREFS_SESSION_KEY] = prefs
        self._queue_prefs_cache = prefs
        return prefs

    def get_paginate_by(self, queryset):
        """Page size chosen by the user (?per_page=N or "all")."""
        per_page = self._queue_prefs()["per_page"]
        return self.PER_PAGE_ALL if per_page == "all" else per_page

    def get_ordering(self):
        """Group first, then the usual order inside each group.

        Sorting happens before pagination, so a menu is never scattered over the pages
        (with 80 workflows and 50 per page, a 3-item menu used to show 2 on one page).
        """
        inner = super().get_ordering()
        inner = [inner] if isinstance(inner, str) else list(inner or [])
        group = self._queue_prefs()["group"]
        menu_rank = Case(
            *[When(category=key, then=Value(position)) for position, key in enumerate(CATEGORY_ORDER)],
            default=Value(len(CATEGORY_ORDER)),
            output_field=IntegerField(),
        )
        if group == "none":
            return [menu_rank, "category", *inner]      # menu, then simply the most recent first
        by_account = [Lower("game_account__name"), Lower("account__label"), "game_account_id"]
        if group == "account":
            return [*by_account, menu_rank, "category", "workflow_type", *inner]
        return [menu_rank, "category", "workflow_type", *by_account, *inner]
    queryset = Workflow.objects.select_related("account", "game_account", "node", "active_run")

    def get_queryset(self):
        self._backfill_recent_workflows()
        qs = super().get_queryset()
        # Show archived only when explicitly requested
        if self.request.GET.get("archived") == "1":
            return qs.filter(archived_at__isnull=False)
        return qs.filter(archived_at__isnull=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        workflows = list(context.get("page_obj").object_list if context.get("page_obj") else context.get("object_list", []))
        workflow_ids = [workflow.pk for workflow in workflows]

        # Auto-prune old runs for workflows on this page before building the display maps.
        # This ensures the limit is enforced without requiring the user to open each workflow.
        if workflow_ids:
            self._prune_runs_for_workflows(workflow_ids)

        run_map = {}
        if workflow_ids:
            for run in (
                WorkflowRun.objects.filter(
                    workflow_id__in=workflow_ids,
                    archived_at__isnull=True,
                )
                .annotate(
                    row_number=Window(
                        expression=RowNumber(),
                        partition_by=[F("workflow_id")],
                        order_by=[F("sequence").desc(), F("created_at").desc()],
                    )
                )
                .filter(row_number__lte=3)
                .order_by("workflow_id", "-sequence", "-created_at")
            ):
                run_map.setdefault(run.workflow_id, []).append(run)

        # Load recent jobs per workflow (for preview display).
        # One small query per workflow with LIMIT 5 is much faster than a single
        # unbounded query across all workflows — avoids scanning thousands of rows
        # for long-running workflows that accumulate many history entries.
        recent_job_map: dict = {}

        # N-89: what the jobs say about each workflow, by the one shared rule
        facts = workflow_status.job_facts(workflow_ids) if workflow_ids else {}

        workflow_rows = [
            self._build_workflow_row(
                workflow,
                run_map.get(workflow.pk, []),
                {},
                recent_job_map.get(workflow.pk, []),
                facts=facts.get(workflow.pk),
            )
            for workflow in workflows
        ]
        # Global queryset = all non-archived workflows, no status filter applied
        # Stats bar always shows full picture regardless of active list filter
        archived_view = self.request.GET.get("archived") == "1"
        context["_global_qs"] = Workflow.objects.filter(
            archived_at__isnull=not archived_view
        )
        prefs = self._queue_prefs()
        context["workflow_rows"] = workflow_rows
        # same rule as the rows, over every workflow of the list (not only this page)
        context["workflow_summary"] = workflow_status.status_summary(archived=archived_view)
        context["workflow_groups"] = self._group_rows(workflow_rows, prefs["group"], self._group_totals(prefs["group"]))
        context["group_mode"] = prefs["group"]
        context["group_options"] = [
            {"key": key, "label": label, "url": self._prefs_url(group=key), "active": key == prefs["group"]}
            for key, label in self.GROUP_MODES
        ]
        context["per_page_options"] = [
            {"label": str(size), "url": self._prefs_url(per_page=size), "active": prefs["per_page"] == size}
            for size in self.PER_PAGE_OPTIONS
        ] + [{"label": "Todos", "url": self._prefs_url(per_page="all"), "active": prefs["per_page"] == "all"}]
        context["job_view_mode"] = "ops"
        # N-201: how far a deletion in the background got
        from apps.jobs.services import bulk_delete

        bulk_delete.resume_if_cut(self.request.user.pk)          # cut by a restart: it goes on
        context["bulk_delete"] = bulk_delete.progress(self.request.user.pk)
        return context

    def _prefs_url(self, **changes) -> str:
        """Current filters with one preference changed (back to the first page)."""
        query = self.request.GET.copy()
        query.pop("page", None)
        for key, value in changes.items():
            query[key] = str(value)
        return "?" + query.urlencode()

    def _group_totals(self, mode: str) -> dict:
        """How many workflows each group has in the whole filtered list, not only on this page."""
        totals: Counter = Counter()
        counted = (
            self.object_list.order_by()
            .values("category", "workflow_type", "game_account_id", "account_id")
            .annotate(total=Count("pk"))
        )
        for item in counted:
            category = item["category"] or "other"
            owner = str(item["game_account_id"] or item["account_id"])
            if mode == "account":
                totals[owner] += item["total"]
                totals[(owner, category)] += item["total"]
            else:
                totals[category] += item["total"]
                totals[(category, item["workflow_type"])] += item["total"]
        return totals

    @staticmethod
    def _menu_meta(category: str) -> dict:
        meta = CATEGORY_META.get(category, {})
        return {
            "label": meta.get("label", (category or "Outros").replace("_", " ").title()),
            "icon": meta.get("icon", "bi-grid"),
            "color": meta.get("color", "var(--ik-muted)"),
            "image_url": static(meta["image"]) if meta.get("image") else "",
        }

    # order in which a header sums up what is inside it: what needs attention first
    _STATUS_ORDER = ("problem", "active", "waiting", "paused", "finished", "cancelled", "draft")

    @classmethod
    def _status_summary(cls, rows: list) -> list:
        """[{"status", "label", "color", "count"}] of the rows, most urgent first."""
        counts: dict = {}
        for row in rows:
            entry = counts.setdefault(row["status"], {
                "status": row["status"], "label": row["status_label"],
                "color": _WORKFLOW_BORDER_COLOR.get(row["status"], "var(--ik-line)"), "count": 0,
            })
            entry["count"] += 1
        rank = {status: position for position, status in enumerate(cls._STATUS_ORDER)}
        return sorted(counts.values(), key=lambda entry: rank.get(entry["status"], len(rank)))

    @classmethod
    def _group_rows(cls, workflow_rows: list, mode: str = "menu", totals: dict | None = None) -> list:
        """Rows of the page as groups with sub-groups, in the order they arrive.

        menu:    menu (category) > action (workflow type)
        account: account > menu
        none:    menu only, marked `light` (a thin divider instead of a header bar), no sub-groups

        Each group / sub-group carries `shown` (rows on this page) and `total` (whole
        filtered list), so a group cut by the page break says so.
        """
        totals = totals or {}
        groups: list = []
        index: dict = {}
        for row in workflow_rows:
            workflow = row["workflow"]
            category = workflow.category or "other"
            if mode == "account":
                owner = str(workflow.game_account_id or workflow.account_id)
                game_account = workflow.game_account
                name = (game_account.name or game_account.server_id) if game_account else workflow.account.label
                group_key = owner
                group_view = {
                    "label": name, "icon": "bi-person-circle", "color": "var(--ik-sea)", "is_account": True,
                    "image_url": avatar_url(game_account) if game_account else "",
                    "initials": initials(name),
                    "detail": " / ".join(part for part in (workflow.account.label, game_account.server_id if game_account else "") if part),
                }
                filter_url = f"?game_account={workflow.game_account_id}" if workflow.game_account_id else f"?account={workflow.account_id}"
                menu = cls._menu_meta(category)
                sub_key, sub_view = category, {"label": menu["label"], "icon": menu["icon"], "color": menu["color"]}
            else:
                group_key, group_view = category, {**cls._menu_meta(category), "is_account": False, "initials": "", "detail": ""}
                filter_url = f"?category={category}" if category in CATEGORY_META else ""
                sub_key = workflow.workflow_type
                sub_view = {"label": row["type_label"], "icon": row["type_icon"], "color": group_view["color"]}
                if mode == "none":
                    sub_key, sub_view = "all", {"label": "", "icon": "", "color": ""}

            group = index.get(group_key)
            if group is None:
                group = {"key": group_key, **group_view, "filter_url": filter_url, "subgroups": [], "_subs": {}, "shown": 0}
                group["light"] = mode == "none"
                group["total"] = totals.get(group_key, 0)
                index[group_key] = group
                groups.append(group)
            sub = group["_subs"].get(sub_key)
            if sub is None:
                sub = {"key": f"{group_key}/{sub_key}", **sub_view, "rows": [], "shown": 0, "total": totals.get((group_key, sub_key), 0)}
                group["_subs"][sub_key] = sub
                group["subgroups"].append(sub)
            sub["rows"].append(row)
            sub["shown"] += 1
            group["shown"] += 1
        for group in groups:
            group.pop("_subs")
            group["total"] = max(group["total"], group["shown"])
            group["statuses"] = cls._status_summary([row for sub in group["subgroups"] for row in sub["rows"]])
            for sub in group["subgroups"]:
                sub["total"] = max(sub["total"], sub["shown"])
                sub["statuses"] = cls._status_summary(sub["rows"])
        return groups

    @staticmethod
    def _prune_runs_for_workflows(workflow_ids: list) -> None:
        """Archive excess WorkflowRuns for each workflow on the current page.

        Reads the ``workflow_max_runs_per_workflow`` setting and, for each
        workflow that exceeds the limit, archives the oldest runs in bulk.
        This keeps the active run count bounded without requiring the user
        to open each workflow individually.
        """
        from apps.settings_app.utils import get_int_setting as _get_int
        max_runs = _get_int("workflow_max_runs_per_workflow", 150)

        # Count active runs per workflow in a single query
        from django.db.models import Count as _Count
        counts = {
            row["workflow_id"]: row["cnt"]
            for row in WorkflowRun.objects
            .filter(workflow_id__in=workflow_ids, archived_at__isnull=True)
            .values("workflow_id")
            .annotate(cnt=_Count("id"))
        }

        now = timezone.now()
        for wf_id, total in counts.items():
            if total <= max_runs:
                continue
            excess = total - max_runs
            old_run_ids = list(
                WorkflowRun.objects
                .filter(workflow_id=wf_id, archived_at__isnull=True)
                .order_by("sequence")
                .values_list("pk", flat=True)[:excess]
            )
            if not old_run_ids:
                continue
            # Cancel any still-queued/scheduled jobs in these runs
            Job.objects.filter(
                workflow_run_id__in=old_run_ids,
                status__in=("scheduled", "queued"),
            ).update(status="cancelled", finished_at=now)
            # Archive all jobs in these runs (makes them invisible without deleting history)
            Job.objects.filter(
                workflow_run_id__in=old_run_ids,
                archived_at__isnull=True,
            ).update(archived_at=now)
            WorkflowRun.objects.filter(pk__in=old_run_ids).update(archived_at=now)

    @staticmethod
    def _purge_legacy_jobs() -> int:
        """Delete ALL finished/error/cancelled jobs that have no workflow (legacy, pre-workflow system).

        Runs in batches of 5000 until none remain. Skips jobs still referenced by
        market orders or generals-bank records. JobLog records are deleted explicitly
        before jobs to avoid slow implicit CASCADE.

        Returns total number of deleted jobs.
        """
        from django.db import connection as _conn

        # IDs referenced by business tables — never delete these
        with _conn.cursor() as cur:
            cur.execute("""
                SELECT sell_job_id FROM market_internalmarketorder WHERE sell_job_id IS NOT NULL
                UNION
                SELECT buy_job_id FROM market_internalmarketorder WHERE buy_job_id IS NOT NULL
                UNION
                SELECT redistribution_job_id FROM market_internalmarketorder WHERE redistribution_job_id IS NOT NULL
                UNION
                SELECT manager_job_id FROM generals_bank_generalsbankcycle WHERE manager_job_id IS NOT NULL
                UNION
                SELECT buy_job_id FROM generals_bank_generalsbankcycle WHERE buy_job_id IS NOT NULL
                UNION
                SELECT sell_job_id FROM generals_bank_generalsbankcycletask WHERE sell_job_id IS NOT NULL
                UNION
                SELECT training_job_id FROM generals_bank_generalsbankcycletask WHERE training_job_id IS NOT NULL
                UNION
                SELECT transport_job_id FROM generals_bank_generalsbankcycletask WHERE transport_job_id IS NOT NULL
            """)
            protected_ids = {row[0] for row in cur.fetchall() if row[0]}

        base_qs = Job.objects.filter(
            workflow_id__isnull=True,
            status__in=("finished", "error", "cancelled"),
        )
        if protected_ids:
            base_qs = base_qs.exclude(pk__in=protected_ids)

        from apps.jobs.models import JobLog as _JobLog
        total_deleted = 0
        while True:
            batch_ids = list(base_qs.values_list("pk", flat=True)[:5000])
            if not batch_ids:
                break
            _JobLog.objects.filter(job_id__in=batch_ids).delete()
            Job.objects.filter(pk__in=batch_ids).delete()
            total_deleted += len(batch_ids)

        return total_deleted

    @staticmethod
    def _backfill_recent_workflows(limit=200):
        # Only backfill ACTIVE jobs — finished/cancelled history is not auto-recreated
        legacy_jobs = list(
            Job.objects.filter(
                workflow__isnull=True,
                status__in=("queued", "running", "scheduled"),
            )
            .values_list("pk", "root_job_id")
            .order_by("-created_at")[:limit]
        )
        # Collect unique chain root IDs
        chain_root_ids = {root_id if root_id else pk for pk, root_id in legacy_jobs}
        processed = set()
        for chain_root_id in chain_root_ids:
            if chain_root_id in processed:
                continue
            processed.add(chain_root_id)
            root_job = (
                Job.objects.filter(pk=chain_root_id)
                .select_related("account", "game_account", "node")
                .first()
            )
            if root_job is not None:
                ensure_workflow_for_job(root_job)

    @staticmethod
    def _workflow_summary(workflow_rows):
        summary = {"total": len(workflow_rows), "active": 0, "waiting": 0, "problem": 0, "paused": 0, "finished": 0}
        for row in workflow_rows:
            key = row["status"] if isinstance(row, dict) else row.status
            if key in summary:
                summary[key] += 1
        return summary

    @staticmethod
    def _parse_workflow_json(raw):
        try:
            data = json.loads(raw or "{}")
        except Exception:
            data = {}
        return data if isinstance(data, dict) else {}

    @classmethod
    def _workflow_title(cls, workflow, config):
        action_name = str(config.get("action_name") or "").strip()
        if action_name:
            return action_name
        return workflow.workflow_type.replace("_", " ").title()

    @classmethod
    def _build_workflow_row(cls, workflow, runs, job_map, recent_jobs=None, facts=None):
        scope = cls._parse_workflow_json(workflow.scope_json)
        config = cls._parse_workflow_json(workflow.config_json)
        active_run = workflow.active_run or (runs[0] if runs else None)
        preview_jobs = job_map.get(active_run.pk, []) if active_run else []
        city_label = scope.get("city_name") or (f"{scope.get('city_count')} cidades" if scope.get("city_count") else "")
        scope_parts = [workflow.account.label]
        if workflow.game_account:
            scope_parts.append(workflow.game_account.name or workflow.game_account.server_id)
        if city_label:
            scope_parts.append(str(city_label))

        # the status shown is the reality of the jobs, by the rule everything else uses (N-89)
        effective_status = workflow_status.effective_status(workflow, facts, recurring=bool(config.get("recurring")))
        status_choices = dict(Workflow.STATUS_CHOICES)
        recent_active_job = next((j for j in (recent_jobs or []) if j.status in ("running", "queued", "scheduled")), None)

        return {
            "workflow": workflow,
            "title": cls._workflow_title(workflow, config),
            "type_label": workflow_type_info(workflow.workflow_type)["label"],
            "type_icon": workflow_type_info(workflow.workflow_type)["icon"],
            "recurring": workflow_type_info(workflow.workflow_type)["recurring"],
            "category_label": CATEGORY_META.get(workflow.category, {}).get("label", workflow.category or "Operacional"),
            "category_icon": CATEGORY_META.get(workflow.category, {}).get("icon", "bi-diagram-3"),
            "scope_label": " / ".join(scope_parts),
            "scope": scope,
            "config": config,
            "status": effective_status,
            "status_label": status_choices.get(effective_status, effective_status),
            "status_border_color": _WORKFLOW_BORDER_COLOR.get(effective_status, "var(--ik-line)"),
            "active_run": active_run,
            "recent_runs": runs,
            "preview_jobs": preview_jobs,
            "recent_active_job": recent_active_job,
            "job_count": len(recent_jobs) if recent_jobs is not None else workflow.jobs.count(),
            "run_count": len(runs),
            "can_pause": effective_status in ("active", "waiting"),
            "can_resume": workflow.status == "paused",
            "can_cancel": effective_status in _WORKFLOW_CANCELABLE,
            "can_delete": workflow.status in _WORKFLOW_DELETABLE,
        }


class WorkflowLiveStatusView(LoginRequiredMixin, View):
    """GET: status de cada workflow da fila e o resumo, em JSON (N-89).

    A pagina consulta isto a cada poucos segundos e atualiza a tela no lugar, em vez de
    recarregar ~500 KB de HTML. Somente leitura: nao poda ciclos nem cria workflows.
    """

    def get(self, request):
        archived = request.GET.get("archived") == "1"
        workflows = list(
            Workflow.objects.filter(archived_at__isnull=not archived)
            .select_related("active_run")
            .only("id", "status", "config_json", "next_scheduled_for", "last_event_at", "active_run__sequence", "active_run__status")
        )
        facts = workflow_status.job_facts(archived=archived)
        labels = dict(Workflow.STATUS_CHOICES)
        summary = dict.fromkeys(workflow_status.SUMMARY_KEYS, 0)
        rows = {}
        for workflow in workflows:
            status = workflow_status.effective_status(workflow, facts.get(workflow.pk))
            if status in summary:
                summary[status] += 1
            run = workflow.active_run
            rows[str(workflow.pk)] = {
                "status": status,
                "label": labels.get(status, status),
                "badge": status_badge_class(status),
                "color": workflow_status.STATUS_COLORS.get(status, "var(--ik-line)"),
                "cycle": f"Ciclo {run.sequence} \u00b7 {run.get_status_display()}" if run else "",
                "next": timezone.localtime(workflow.next_scheduled_for).strftime("%d/%m %H:%M") if workflow.next_scheduled_for else "",
                "last": f"{timesince(workflow.last_event_at)} atr\u00e1s" if workflow.last_event_at else "",
            }
        summary["total"] = sum(summary.values())
        response = JsonResponse({"summary": summary, "workflows": rows})
        response["Cache-Control"] = "no-store"
        return response


class WorkflowDetailView(LoginRequiredMixin, DetailView):
    model = Workflow
    template_name = "jobs/workflow_detail.html"
    context_object_name = "workflow"

    def get_queryset(self):
        return super().get_queryset().select_related("account", "game_account", "node", "active_run")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        workflow = self.object
        scope = WorkflowListView._parse_workflow_json(workflow.scope_json)
        config = WorkflowListView._parse_workflow_json(workflow.config_json)
        context["scope"] = scope
        context["config"] = config
        context["workflow_title"] = WorkflowListView._workflow_title(workflow, config)
        context["category_label"] = CATEGORY_META.get(workflow.category, {}).get("label", workflow.category or "Operacional")
        context["category_icon"] = CATEGORY_META.get(workflow.category, {}).get("icon", "bi-diagram-3")
        context["status_label"] = dict(Workflow.STATUS_CHOICES).get(workflow.status, workflow.status)
        context["run_count"] = workflow.runs.count()
        context["can_pause"] = workflow.status in ("active", "waiting")
        context["can_resume"] = workflow.status == "paused"
        context["can_cancel"] = workflow.status in _WORKFLOW_CANCELABLE
        context["can_delete"] = workflow.status in _WORKFLOW_DELETABLE
        return context


class WorkflowRunsPartialView(LoginRequiredMixin, View):
    def get(self, request, pk):
        workflow = get_object_or_404(Workflow, pk=pk)

        # Auto-archive old runs if workflow exceeds the configured limit
        from apps.settings_app.utils import get_int_setting as _get_int
        max_runs = _get_int("workflow_max_runs_per_workflow", 150)
        total_runs = WorkflowRun.objects.filter(workflow=workflow, archived_at__isnull=True).count()
        if total_runs > max_runs:
            excess = total_runs - max_runs
            old_run_ids = list(
                WorkflowRun.objects.filter(workflow=workflow, archived_at__isnull=True)
                .order_by("sequence")
                .values_list("pk", flat=True)[:excess]
            )
            # Cancel any active jobs in these runs before archiving — agent must not execute them
            now_ts = timezone.now()
            Job.objects.filter(
                workflow_run_id__in=old_run_ids,
                status__in=("scheduled", "queued"),
            ).update(status="cancelled", finished_at=now_ts)
            # Archive all jobs in these runs (invisible without deleting history)
            Job.objects.filter(
                workflow_run_id__in=old_run_ids,
                archived_at__isnull=True,
            ).update(archived_at=now_ts)
            WorkflowRun.objects.filter(pk__in=old_run_ids).update(archived_at=now_ts)

        page = max(1, int(request.GET.get("page", 1) or 1))
        per_page = 20
        show_archived = request.GET.get("archived") == "1"

        if show_archived:
            # Show jobs that are archived (either via job.archived_at or their run is archived)
            jobs_qs = (
                Job.objects.filter(workflow=workflow)
                .filter(
                    models.Q(archived_at__isnull=False)
                    | models.Q(workflow_run__archived_at__isnull=False)
                )
                .select_related("account", "game_account")
                .order_by("-created_at")
            )
        else:
            # Show only non-archived jobs
            jobs_qs = (
                Job.objects.filter(workflow=workflow, archived_at__isnull=True)
                .filter(
                    models.Q(workflow_run__isnull=True)
                    | models.Q(workflow_run__archived_at__isnull=True)
                )
                .select_related("account", "game_account")
                .order_by("-created_at")
            )
        archived_count = (
            Job.objects.filter(workflow=workflow)
            .filter(
                models.Q(archived_at__isnull=False)
                | models.Q(workflow_run__archived_at__isnull=False)
            )
            .count()
            if not show_archived else 0
        )
        # Cap visible jobs to avoid showing hundreds of historical entries.
        # Archived jobs are accessible via ?archived=1.
        _JOB_DISPLAY_LIMIT = 100
        all_jobs = list(jobs_qs[:_JOB_DISPLAY_LIMIT])
        total = len(all_jobs)
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        raw_jobs = all_jobs[(page - 1) * per_page: page * per_page]
        job_rows = []
        for job in raw_jobs:
            display_name, city = _job_display(job)
            job_rows.append({
                "job": job,
                "display_name": display_name,
                "city": city,
                "can_cancel": job.status in ("queued", "running", "scheduled"),
                "can_run_now": _can_execute_now(job),
                "can_retry": _can_retry(job),
            })
        return render(request, "jobs/partials/workflow_runs.html", {
            "workflow": workflow,
            "job_rows": job_rows,
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "has_prev": page > 1,
            "has_next": page < total_pages,
            "show_archived": show_archived,
            "archived_count": archived_count,
        })


class WorkflowRunJobsPartialView(LoginRequiredMixin, View):
    """Child jobs of a given job in the workflow chain."""
    def get(self, request, pk, run_pk):
        workflow = get_object_or_404(Workflow, pk=pk)
        parent_job = get_object_or_404(Job, pk=run_pk)
        jobs = list(
            Job.objects.filter(source_job_id=parent_job.pk)
            .select_related("account", "game_account")
            .order_by("-created_at")
        )
        return render(request, "jobs/partials/workflow_run_jobs.html", {
            "workflow": workflow,
            "parent_job": parent_job,
            "jobs": jobs,
        })


class WorkflowLogsPartialView(LoginRequiredMixin, View):
    """Logs of a workflow, one block per cycle (N-91): newest cycle first, lines in order inside it."""

    CYCLES_PER_PAGE = 10

    def get(self, request, pk):
        workflow = get_object_or_404(Workflow, pk=pk)
        page = max(1, _to_int(request.GET.get("page"), 1))
        per_page = self.CYCLES_PER_PAGE
        with_logs = WorkflowRun.objects.filter(workflow=workflow).filter(
            Exists(JobLog.objects.filter(job__workflow_run=OuterRef("pk")))
        )
        total = with_logs.count()
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = min(page, total_pages)
        runs = list(
            with_logs.annotate(first_start=Min("jobs__started_at"))
            .order_by(F("first_start").desc(nulls_last=True), "-sequence")[(page - 1) * per_page: page * per_page]
        )
        cycles = _workflow_log_cycles(
            runs, lambda ids: LogContext.for_game_accounts([workflow.game_account_id, *ids])
        )
        entries = [entry for cycle in cycles for entry in cycle["entries"]]
        return render(request, "jobs/partials/workflow_logs.html", {
            "workflow": workflow,
            "cycles": cycles,
            "log_levels": level_counts(entries),
            "log_note": f"{len(cycles)} ciclo{'s' if len(cycles) != 1 else ''} nesta página",
            "page": page,
            "per_page": per_page,
            "total": total,
            "total_pages": total_pages,
            "has_prev": page > 1,
            "has_next": page < total_pages,
        })


class WorkflowActionView(LoginRequiredMixin, View):
    _TRANSITIONS = {
        "pause": {"from": {"active", "waiting"}, "to": "paused"},
        "resume": {"from": {"paused"}, "to": "active"},
        "cancel": {"from": _WORKFLOW_CANCELABLE, "to": "cancelled"},
    }

    def post(self, request, pk):
        workflow = get_object_or_404(Workflow, pk=pk)
        action = request.POST.get("workflow_action", "").strip()
        now = timezone.now()
        workflow_jobs = Job.objects.filter(workflow=workflow)

        if action == "delete":
            # N-59: "excluir workflow" must actually remove its jobs too — they
            # used to only get cancelled (if still active) and then orphaned
            # (workflow set to NULL), which left them behind forever in the
            # tech view. Deleting the jobs cascades their logs and construction
            # reservations (Job -> JobLog/ConstructionResourceReservation are
            # on_delete=CASCADE).
            workflow_jobs.delete()
            workflow.delete()
            resp = HttpResponse(status=200)
            resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": "Workflow e seus jobs excluídos."}})
            resp["HX-Redirect"] = "/jobs/"
            return resp

        transition = self._TRANSITIONS.get(action)
        if not transition or workflow.status not in transition["from"]:
            resp = HttpResponse(status=400)
            resp["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": f"Ação '{action}' não permitida no estado atual ({workflow.status})."}})
            return resp

        workflow.status = transition["to"]
        update_fields = ["status", "updated_at"]

        if action == "pause":
            workflow.paused_at = now
            update_fields.append("paused_at")
            scheduled_jobs = list(workflow_jobs.filter(status="scheduled").order_by("scheduled_for"))
            if scheduled_jobs:
                earliest = scheduled_jobs[0].scheduled_for
                if earliest and (workflow.next_scheduled_for is None or earliest < workflow.next_scheduled_for):
                    workflow.next_scheduled_for = earliest
                    update_fields.append("next_scheduled_for")
        elif action == "resume":
            workflow.paused_at = None
            update_fields.append("paused_at")

        workflow.save(update_fields=update_fields)

        if action == "pause":
            workflow_jobs.filter(
                status="scheduled",
            ).update(status="cancelled", finished_at=now, updated_at=now, lease_expires_at=None)
        elif action == "resume":
            # N-135: resume the workflow's own action (the construction plan, not the last market follow-up)
            root_action = (Job.objects.filter(pk=workflow.root_job_id).values_list("action_code", flat=True).first()
                           if workflow.root_job_id else None)
            # N-138: a workflow can run its action in parallel branches (troops and fleet): each one restarts
            branches = {}
            for job in (workflow_jobs.filter(action_code=root_action).order_by("created_at") if root_action else []):
                branches[job.root_job_id or job.pk] = job
            restart = list(branches.values()) or [j for j in [workflow_jobs.order_by("-created_at").first()] if j is not None]
            eta = workflow.next_scheduled_for or now
            if eta < now:
                eta = now
            for latest in restart:
                resumed = create_job_with_workflow(
                    account=latest.account,
                    game_account=latest.game_account,
                    node=latest.node,
                    profile=latest.profile,
                    action_code=latest.action_code,
                    inputs=latest.inputs_json,
                    timeout_sec=latest.timeout_sec,
                    source_job=latest,
                    status="scheduled",
                    scheduled_for=eta,
                    start_new_run=False,
                    trigger_type="manual_resume",
                    explicit_workflow=workflow,
                )
                JobLog.objects.create(
                    job=resumed,
                    level="info",
                    message=f"Workflow retomado. Reagendado para {eta.isoformat()} (era next_scheduled_for={workflow.next_scheduled_for}).",
                )
                if workflow.next_scheduled_for is not None:
                    workflow.next_scheduled_for = None
                    workflow.save(update_fields=["next_scheduled_for", "updated_at"])
                transaction.on_commit(lambda job=resumed, when=eta: dispatch_job(job, eta=when))
        elif action == "cancel":
            workflow_jobs.filter(
                status__in=("queued", "running", "scheduled"),
            ).update(status="cancelled", finished_at=now, updated_at=now, lease_expires_at=None)
            _cancel_active_construction_reservations_for_jobs(workflow_jobs)

        labels = {"pause": "Workflow pausado.", "resume": "Workflow retomado.", "cancel": "Workflow cancelado."}
        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": labels[action]}})
        resp["HX-Refresh"] = "true"
        return resp


class WorkflowArchiveView(LoginRequiredMixin, View):
    """Archive or unarchive a workflow. Archived workflows hidden from main list."""

    def post(self, request, pk):
        workflow = get_object_or_404(Workflow, pk=pk)
        now = timezone.now()
        if workflow.archived_at:
            workflow.archived_at = None
            msg = "Workflow restaurado."
        else:
            workflow.archived_at = now
            msg = "Workflow arquivado."
        workflow.save(update_fields=["archived_at", "updated_at"])
        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": msg}})
        resp["HX-Refresh"] = "true"
        return resp


class WorkflowAutoArchiveView(LoginRequiredMixin, View):
    """Auto-archive workflows inactive for more than N days."""

    def post(self, request):
        try:
            days = max(1, int(request.POST.get("days", 7)))
        except (ValueError, TypeError):
            days = 7
        cutoff = timezone.now() - timedelta(days=days)
        qs = Workflow.objects.filter(
            archived_at__isnull=True,
            status__in=("finished", "cancelled"),
        ).filter(
            models.Q(last_event_at__lt=cutoff) | models.Q(last_event_at__isnull=True, updated_at__lt=cutoff)
        )
        count = qs.count()
        qs.update(archived_at=timezone.now())
        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": f"{count} workflow(s) arquivado(s)."}})
        resp["HX-Refresh"] = "true"
        return resp


def _filtered_workflow_queryset_from_querystring(querystring: str):
    """Rebuild the exact queryset shown by WorkflowListView for a given querystring.

    Used by the "select all filtered" bulk actions: the frontend sends the list
    page's current querystring so "todos" means everything matching the filters
    actually on screen, never every workflow in the system.
    """
    params = QueryDict(querystring or "")
    qs = Workflow.objects.filter(archived_at__isnull=(params.get("archived") != "1"))
    return WorkflowFilter(params, queryset=qs).qs


class WorkflowBulkArchiveView(LoginRequiredMixin, View):
    def post(self, request):
        pks = request.POST.getlist("workflow_ids[]")
        delete_all = request.POST.get("delete_all") == "true"
        if not pks and not delete_all:
            resp = HttpResponse(status=400)
            resp["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": "Nenhum workflow selecionado."}})
            return resp
        now = timezone.now()
        if delete_all:
            qs = _filtered_workflow_queryset_from_querystring(request.POST.get("querystring", "")).filter(archived_at__isnull=True)
        else:
            qs = Workflow.objects.filter(pk__in=pks, archived_at__isnull=True)
        count = qs.update(archived_at=now)
        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": f"{count} workflow(s) arquivado(s)."}})
        resp["HX-Refresh"] = "true"
        return resp


class WorkflowBulkDeleteView(LoginRequiredMixin, View):
    def post(self, request):
        pks = request.POST.getlist("workflow_ids[]")
        delete_all = request.POST.get("delete_all") == "true"

        if not pks and not delete_all:
            resp = HttpResponse(status=400)
            resp["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": "Nenhum workflow selecionado."}})
            return resp

        if delete_all:
            qs = _filtered_workflow_queryset_from_querystring(request.POST.get("querystring", ""))
        else:
            qs = Workflow.objects.filter(pk__in=pks)

        # N-59: the jobs (with their logs and reservations) go before the workflows — Job.workflow is SET_NULL, so
        # deleting the workflows first would orphan them. N-201: in small batches off the request (all at once
        # loaded everything into memory, ran past the page's time and nothing was deleted)
        from apps.jobs.services import bulk_delete

        ids = list(qs.values_list("pk", flat=True))
        resp = HttpResponse(status=200)
        if not ids:
            resp["HX-Trigger"] = json.dumps({"toast": {"type": "info", "message": "Nenhum workflow para excluir."}})
            return resp
        outcome = bulk_delete.start(request.user.pk, workflow_ids=ids)
        verb = "Somados à exclusão em andamento" if outcome == "queued" else "Excluindo"
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": f"{verb}: {len(ids)} workflow(s) e seus jobs."}})
        resp["HX-Refresh"] = "true"
        return resp


class BulkDeleteStatusView(LoginRequiredMixin, View):
    """N-201: the deletion banner alone (the list asks it every few seconds while a deletion runs)."""

    def get(self, request):
        from django.shortcuts import render

        from django.shortcuts import redirect

        from apps.jobs.services import bulk_delete

        if request.headers.get("HX-Request") != "true":
            return redirect("jobs:job-list")                 # opened by hand: the list, where the banner lives
        bulk_delete.resume_if_cut(request.user.pk)
        return render(request, "jobs/partials/bulk_delete_banner.html", {"bulk_delete": bulk_delete.progress(request.user.pk)})


class BulkDeleteCancelView(LoginRequiredMixin, View):
    """N-201: stop the deletion in the background; the workflows it hid and did not delete come back."""

    def post(self, request):
        from apps.jobs.services import bulk_delete

        back = bulk_delete.cancel(request.user.pk)
        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": f"Exclusão cancelada; {back} workflow(s) voltaram."}})
        resp["HX-Refresh"] = "true"
        return resp


class WorkflowAwareJobListView(View):
    def get(self, request, *args, **kwargs):
        if request.GET.get("view", "").strip().lower() == "tech":
            return JobListView.as_view()(request, *args, **kwargs)
        return WorkflowListView.as_view()(request, *args, **kwargs)
