"""
Preset execution service — creates jobs for all (game_account, action) pairs.
"""

import json
import logging
import random
from datetime import timedelta

from django.utils import timezone

from apps.jobs.services.workflows import create_job_with_workflow
from core.contracts import ACTION_CATALOG

from .models import Preset


def _city_select_fields(action_code: int) -> list[dict]:
    meta = ACTION_CATALOG.get(int(action_code), {})
    return [f for f in meta.get("inputs", []) if f.get("type") == "city_select"]

# Buildings that are relevant for __auto__ city detection per action code
_AUTO_BUILDING_MAP = {
    17: ("pirateFortress", "reducePiracy"),   # Piracy
    11: ("temple", "shrineOfOlympus"),         # Miracle
    5:  ("temple", "shrineOfOlympus"),         # Shrine loop
    1007: ("temple", "shrineOfOlympus"),
    1203: ("workshop",),                       # Workshop
}


def _resolve_all_cities(ga) -> list | None:
    """Return all city IDs for a game account from its snapshot."""
    try:
        from apps.game.models import AccountSnapshot
        snap = AccountSnapshot.objects.filter(game_account=ga).order_by("-updated_at").first()
        if not snap:
            return None
        import json
        cities = snap.cities if isinstance(snap.cities, list) else json.loads(snap.cities or "[]")
        return [str(c["id"]) for c in cities if c.get("id")]
    except Exception:
        return None


def _resolve_auto_city(ga, action_code: int) -> str | None:
    """Find the city that has the relevant building for the action."""
    try:
        from apps.game.models import AccountSnapshot
        import json
        snap = AccountSnapshot.objects.filter(game_account=ga).order_by("-updated_at").first()
        if not snap:
            return None
        cities = snap.cities if isinstance(snap.cities, list) else json.loads(snap.cities or "[]")
        target_buildings = _AUTO_BUILDING_MAP.get(action_code, ())
        for city in cities:
            for bld in (city.get("buildings") or []):
                if str(bld.get("building") or "").strip() in target_buildings:
                    return str(city["id"])
        # Fallback: first city
        return str(cities[0]["id"]) if cities else None
    except Exception:
        return None

logger = logging.getLogger(__name__)


START_GAP_SECONDS = (20, 60)


class Starts:
    """N-407: the first account of a preset starts now, each other one 20 to 60 seconds after the one before.
    Every job of one account starts together; an account with nothing to create takes no turn."""

    def __init__(self):
        self.now = timezone.now()
        self.offsets: dict[str, int] = {}
        self.last = 0

    def of(self, ga) -> dict:
        key = str(ga.pk)
        if key not in self.offsets:
            if self.offsets:
                self.last += random.randint(*START_GAP_SECONDS)
            self.offsets[key] = self.last
        offset = self.offsets[key]
        if not offset:
            return {"status": "queued"}
        return {"status": "scheduled", "scheduled_for": self.now + timedelta(seconds=offset)}


def last_start_text(report: dict) -> str:
    """ " A última conta começa em cerca de 8 min." for the toast; nothing when they all start now."""
    seconds = int((report or {}).get("last_start") or 0)
    return f" A última conta começa em cerca de {max(1, round(seconds / 60))} min." if seconds else ""


def _spawn_training(ga, inputs: dict, created_by, starts: Starts | None = None) -> int:
    from apps.game.models import AccountSnapshot
    from apps.jobs.services.training import create_training_jobs, drop_account_cities
    from apps.jobs.views.create import _get_cities, _training_form_context

    snapshot = AccountSnapshot.objects.filter(game_account=ga).first()
    cities = _training_form_context(snapshot, _get_cities(ga)).get("training_cities") or []
    inputs = {k: v for k, v in drop_account_cities(inputs).items() if k not in ("city_id", "city", "city_targets")}
    inputs["game_account"] = str(ga.pk)
    return create_training_jobs(ga, inputs, cities, created_by=created_by, start=starts.of(ga) if starts else None)


def execute_preset(preset: Preset, created_by=None, report: dict | None = None, *, decision: str = "all",
                   plan: list | None = None) -> tuple[int, list[str]]:
    """
    Execute a preset by creating one job per (game_account, preset_action) combination.

    N-419: ``plan`` (a list) only collects what would be made, with what already runs like it. ``decision``: "all" makes
    the new ones beside the old, "replace" stops the loops running with other choices, "update" does only that (nothing
    is made for an account that has none running).

    Returns:
        (jobs_created_count, error_messages)
    """
    preset_accounts = list(
        preset.preset_accounts.select_related(
            "game_account",
            "game_account__account",
            "game_account__account__node",
        ).all()
    )
    preset_actions = list(preset.actions.all())
    # N-143: the cities change god before the shrine loop reads which gods they worship
    preset_actions.sort(key=lambda pa: 1 if int(pa.action_code) == 1007 else 0)

    if not preset_accounts:
        return 0, ["Nenhuma conta selecionada no preset."]
    if not preset_actions:
        return 0, ["Nenhuma ação configurada no preset."]

    jobs_created = 0
    errors: list[str] = []
    from apps.jobs.services.eligibility import disabled_reason

    enabled_accounts = []
    for pga in preset_accounts:
        ga = pga.game_account
        reason = disabled_reason(ga.account, ga)
        if reason:
            errors.append(f"{ga.name or ga.server_id}: ignorado no preset ({reason}).")
        else:
            enabled_accounts.append(pga)
    preset_accounts = enabled_accounts
    if not preset_accounts:
        return 0, errors
    preset_ga_ids = {str(pga.game_account_id) for pga in preset_accounts}
    starts = Starts()

    for pa in preset_actions:
        if int(pa.action_code) == 1005 and (plan is not None or decision == "update"):
            continue                        # training compares its own cities when it is made
        if int(pa.action_code) == 35:
            try:
                saved = json.loads(pa.inputs_json or "{}")
            except Exception:
                saved = {}
            if str(saved.get("target_mode") or "") == "island_faith":
                if plan is not None or decision == "update":
                    continue
                # N-141: one plan for every island of the preset's accounts, balanced across them
                from apps.game.services.temples import balance_jobs, islands_for_organization

                islands = [i for i in islands_for_organization() if any(t.game_account_id in preset_ga_ids for t in i.own)]
                try:
                    target = max(1, min(100, int(saved.get("target_value") or 100)))
                except (TypeError, ValueError):
                    target = 100
                try:
                    reserve = max(0, int(saved.get("reserve_citizens") or 0))
                except (TypeError, ValueError):
                    reserve = 0
                jobs_created += balance_jobs(islands, target=target, reserve=reserve, created_by=created_by, start_of=starts.of)
                continue

        # Parse per-account overrides
        try:
            per_account = json.loads(pa.per_account_json or "{}")
        except Exception:
            per_account = {}

        # Parse default inputs
        try:
            default_inputs = json.loads(pa.inputs_json or "{}")
        except Exception:
            default_inputs = {}

        city_mode = per_account.get("__mode__", "all")

        for pga in preset_accounts:
            ga = pga.game_account
            account = ga.account
            node = account.node  # Account.node is a real FK

            # Start with global inputs
            inputs = dict(default_inputs)

            if int(pa.action_code) == 1005:
                # N-138: the preset holds a city rule; each account gets its own cities, troops and fleet
                # in one workflow
                try:
                    jobs_created += _spawn_training(ga, inputs, created_by, starts)
                except Exception as exc:
                    msg = f"Erro ao criar job para {ga} / ac=1005: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                continue
            if int(pa.action_code) == 1203:
                # N-138: every city with a Workshop (the runner's default when no city is given)
                inputs.pop("city_id", None)
                inputs.pop("city", None)
                inputs["game_account"] = str(ga.pk)
                if _already_there(ga, 1203, inputs, report, decision=decision, plan=plan, user=created_by):
                    continue
                try:
                    create_job_with_workflow(account=account, game_account=ga, node=node, profile=None,
                                             action_code=1203, inputs=inputs, **starts.of(ga), start_new_run=True,
                                             trigger_type="manual", created_by=created_by)
                    jobs_created += 1
                except Exception as exc:
                    msg = f"Erro ao criar job para {ga} / ac=1203: {exc}"
                    logger.warning(msg)
                    errors.append(msg)
                continue

            ga_key = str(ga.pk)
            ga_override = per_account.get(ga_key, {})

            city_fields = _city_select_fields(pa.action_code)
            multi_field = next((f for f in city_fields if f.get("multiple")), None)
            single_field = next((f for f in city_fields if not f.get("multiple")), None)

            # Some runners plan across all selected cities in one job (transport
            # distribution, academy scientists, island/world monitors) — everyone
            # else (e.g. donate_loop) processes exactly one city per job and
            # expects a singular "city_id" input, so the multi-select list must be
            # fanned out into one job per city (mirrors JobSubmitView._create_jobs).
            NO_FANOUT_ACTION_CODES = {3, 27, 35, 601, 602}
            fans_out = bool(multi_field) and int(pa.action_code) not in NO_FANOUT_ACTION_CODES

            fanout_city_ids: list[str] = []

            if city_mode == "all":
                city_ids = _resolve_all_cities(ga) or []
                if multi_field:
                    if fans_out:
                        fanout_city_ids = city_ids
                    else:
                        inputs[multi_field["key"]] = city_ids
                elif single_field and city_ids:
                    auto_id = _resolve_auto_city(ga, pa.action_code) or city_ids[0]
                    inputs[single_field["key"]] = auto_id
            elif city_mode == "auto":
                city_id = _resolve_auto_city(ga, pa.action_code)
                if city_id:
                    if single_field:
                        inputs[single_field["key"]] = city_id
                    if multi_field:
                        if fans_out:
                            fanout_city_ids = [city_id]
                        else:
                            inputs[multi_field["key"]] = [city_id]
                    inputs.setdefault("city_id", city_id)
                    inputs.setdefault("city", city_id)
            elif city_mode == "per_account" and ga_override:
                for k, v in ga_override.items():
                    selected = _resolve_all_cities(ga) or [] if v == "__all__" else v
                    if fans_out and multi_field and k == multi_field["key"]:
                        fanout_city_ids = selected if isinstance(selected, list) else [selected]
                    else:
                        inputs[k] = selected

            if fanout_city_ids and multi_field:
                inputs.pop(multi_field["key"], None)

            inputs["game_account"] = str(ga.pk)

            # donate_loop (ac=902/1006) takes a single donation_type string per
            # job, not the multi-select list saved on the preset action — fan out
            # one job per donation type too (mirrors JobSubmitView._create_jobs_for_city).
            donation_types = inputs.pop("donation_type", None)
            if donation_types and not isinstance(donation_types, list):
                donation_types = [donation_types]

            def _spawn(job_inputs: dict) -> None:
                nonlocal jobs_created
                if _already_there(ga, pa.action_code, job_inputs, report, city_picked=city_mode != "per_account",
                                  decision=decision, plan=plan, user=created_by):
                    return
                try:
                    create_job_with_workflow(
                        account=account,
                        game_account=ga,
                        node=node,
                        profile=None,
                        action_code=pa.action_code,
                        inputs=job_inputs,
                        **starts.of(ga),
                        start_new_run=True,
                        trigger_type="manual",
                        created_by=created_by,
                    )
                    jobs_created += 1
                except Exception as exc:
                    msg = f"Erro ao criar job para {ga} / ac={pa.action_code}: {exc}"
                    logger.warning(msg)
                    errors.append(msg)

            def _spawn_with_donation_types(job_inputs: dict) -> None:
                if donation_types:
                    for donation_type in donation_types:
                        _spawn({**job_inputs, "donation_type": donation_type})
                else:
                    _spawn(job_inputs)

            if fanout_city_ids:
                for city_id in fanout_city_ids:
                    per_city_inputs = dict(inputs)
                    per_city_inputs["city_id"] = str(city_id)
                    _spawn_with_donation_types(per_city_inputs)
            else:
                _spawn_with_donation_types(inputs)

    if report is not None:
        report["last_start"] = starts.last
    return jobs_created, errors


def _already_there(ga, action_code, inputs, report, city_picked=True, *, decision="all", plan=None, user=None) -> bool:
    """N-321: a preset run again does not repeat what is already running the same way; it counts what it skipped
    and what was made next to something alike. N-419: or takes the place of what runs with other choices."""
    from apps.jobs.services import duplicates

    try:
        found = duplicates.check(ga, action_code, inputs, city_picked=city_picked)
    except Exception:
        logger.exception("N-321: duplicate check failed for %s / ac=%s", ga, action_code)
        return plan is not None or decision == "update"
    if plan is not None:
        plan.append(found)
        return True
    report = report if report is not None else {}
    replaces = duplicates.needs_choice(found)
    if replaces and (decision in ("replace", "update") or found.action_code in duplicates.EXCLUSIVE_ACTIONS):
        duplicates.cancel(found.alike, user=user)
        report["replaced"] = report.get("replaced", 0) + 1
    elif found.same:
        report["skipped"] = report.get("skipped", 0) + 1
    elif found.alike and decision != "update":
        report["alike"] = report.get("alike", 0) + 1
    return bool(found.same) or (decision == "update" and not replaces)


def running_otherwise(preset: Preset) -> list[dict]:
    """N-419: the loops of the preset's accounts that run with other choices than the preset has now, the accounts with the
    same differences together: [{action, icon, diffs, jobs: [{ga, job}], exclusive}]."""
    from core.actions import ACTION_CATALOG

    from apps.jobs.services import duplicates

    plan: list = []
    execute_preset(preset, plan=plan)
    groups: dict[str, dict] = {}
    seen = set()
    for item in plan:
        if not duplicates.needs_choice(item):
            continue
        names = None
        for job in item.alike:
            if job.pk in seen:
                continue
            seen.add(job.pk)
            names = duplicates.city_names(item.game_account) if names is None else names
            try:
                theirs = json.loads(job.inputs_json or "{}")
            except ValueError:
                theirs = {}
            diffs = duplicates.differences(item.action_code, item.inputs, theirs if isinstance(theirs, dict) else {}, names)
            meta = ACTION_CATALOG.get(item.action_code) or {}
            key = json.dumps([item.action_code, diffs], sort_keys=True, ensure_ascii=False)
            group = groups.setdefault(key, {"action": meta.get("name", ""), "icon": meta.get("icon", "bi-play"), "diffs": diffs,
                                            "jobs": [], "exclusive": item.action_code in duplicates.EXCLUSIVE_ACTIONS})
            group["jobs"].append({"ga": item.game_account, "job": job})
    return sorted(groups.values(), key=lambda group: (group["action"], -len(group["jobs"])))


def _seeded_key(organization) -> str:
    return f"common_presets_seeded:{organization.pk}"


def ensure_common_presets(organization) -> int:
    """N-206: every customer organization gets a copy of each common preset of the platform once (a copy it deletes does
    not come back). The copy has the general settings, no accounts and none of the platform's per-account settings."""
    import json

    from apps.orgs.services import DEFAULT_SLUG
    from apps.settings_app.utils import get_setting, set_setting

    from .models import Preset, PresetAction

    if organization is None or organization.slug == DEFAULT_SLUG:
        return 0
    common = list(Preset._base_manager.filter(is_common=True, organization__slug=DEFAULT_SLUG).prefetch_related("actions"))
    if not common:
        return 0
    try:
        seeded = set(json.loads(get_setting(_seeded_key(organization), "[]") or "[]"))
    except ValueError:
        seeded = set()
    missing = [p for p in common if str(p.pk) not in seeded]
    if not missing:
        return 0
    taken = set(Preset._base_manager.filter(organization=organization).values_list("name", flat=True))
    made = 0
    for original in missing:
        name, n = original.name, 2
        while name in taken:
            name, n = f"{original.name} ({n})", n + 1
        copy = Preset._base_manager.create(name=name, description=original.description, organization=organization,
                                           catalog_category=original.catalog_category, source=original)
        for action in PresetAction._base_manager.filter(preset=original).order_by("order"):
            PresetAction._base_manager.create(preset=copy, action_code=action.action_code, action_name=action.action_name,
                                              order=action.order, inputs_json=action.inputs_json, per_account_json="{}")
        taken.add(name)
        seeded.add(str(original.pk))
        made += 1
    set_setting(_seeded_key(organization), json.dumps(sorted(seeded)))
    return made


def catalog_presets() -> dict[str, list[dict]]:
    """N-142: the presets chosen to show up in Ações do Jogo, by category (the request's organization scope applies)."""
    from core.actions.registry import _plain

    from apps.orgs.scope import current_organization

    from .models import Preset

    try:
        ensure_common_presets(current_organization())
    except Exception:  # noqa: BLE001 — the catalog never breaks for this
        pass
    by_category: dict[str, list[dict]] = {}
    presets = (Preset.objects.exclude(catalog_category="").prefetch_related("actions", "preset_accounts").order_by("name"))
    for preset in presets:
        actions = [a.action_name or str(a.action_code) for a in preset.actions.all()]
        accounts = len(preset.preset_accounts.all())
        by_category.setdefault(preset.catalog_category, []).append({
            "pk": preset.pk,
            "name": preset.name,
            "description": preset.description,
            "actions": actions,
            "accounts": accounts,
            "search": _plain(" ".join([preset.name, preset.description, "preset", *actions])),
        })
    return by_category
