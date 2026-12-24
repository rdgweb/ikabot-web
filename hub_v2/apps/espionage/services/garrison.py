"""Estimate surviving defenders without changing the original spy or combat reports."""
from collections import Counter
from copy import deepcopy
import re

from django.db.models import Q
from django.utils import timezone

from apps.combat.models import CombatReport
from apps.espionage.models import SpyReport


def latest_garrisons(org, server, cities):
    from apps.espionage.services.sharing import readings

    known = readings(org, server) if org else SpyReport.objects.none()
    reports = known.filter(
        Q(result_status__icontains="sucesso") | Q(result_status__icontains="success") | Q(result_status=""),
        target_city_id__in=cities, mission_id=6,
    ).only("target_city_id", "target_owner", "target_owner_id", "data_json", "created_at",
           "expires_at", "result_status").order_by("created_at", "pk")
    return {r.target_city_id: r for r in reports if isinstance(r.data_json, dict) and r.data_json}


def _same_defender(report, combat):
    owner = report.target_owner.strip().casefold()
    defender = re.sub(r"\s*\[[^\]]+\]\s*$", "", combat.defender_name).strip().casefold()
    if not owner or not defender or defender != owner or "," in defender:
        return False
    if combat.target_owner_id and report.target_owner_id and combat.target_owner_id != report.target_owner_id:
        return False
    return True


def adjusted_garrisons(org, server, reports):
    """One query for the board. Apply each completed loss only to its own city and unit type."""
    from apps.espionage.api.views import _NAME_TO_ID

    result = {city: (r.data_json, "") for city, r in reports.items()}
    now = timezone.now()
    valid = {city: r for city, r in reports.items() if r.is_mission_success and r.expires_at and r.expires_at > now
             and isinstance(r.data_json, dict) and r.data_json.get("troops_data")}
    if not valid or not org:
        return result
    combats = CombatReport.objects.filter(
        game_account__account__organization=org, game_account__server_id=server, finished=True,
        target_city_id__in=valid.keys(), combat_date__gt=min(r.created_at for r in valid.values()),
        combat_date__lte=now,
    ).only("target_city_id", "target_owner_id", "defender_name", "combat_type", "combat_date",
           "defender_losses").order_by()
    losses = {}
    for combat in combats:
        report = valid[combat.target_city_id]
        if combat.combat_date <= report.created_at or not _same_defender(report, combat):
            continue
        if not isinstance(combat.defender_losses, dict):
            continue
        for key, count in combat.defender_losses.items():
            if not str(key).isdigit() or not str(count).isdigit() or not int(count):
                continue
            uid = int(key)
            if combat.combat_type != ("naval" if 200 <= uid < 300 else "land"):
                continue
            losses.setdefault(combat.target_city_id, Counter())[uid] += int(count)
    for city, counts in losses.items():
        data = deepcopy(valid[city].data_json)
        changes = []
        for group in data.get("troops_data") or []:
            if not isinstance(group, dict):
                continue
            for unit in group.get("units") or []:
                if not isinstance(unit, dict):
                    continue
                name = str(unit.get("name") or "").strip()
                uid = _NAME_TO_ID.get(name)
                if not counts[uid] or not str(unit.get("count")).isdigit():
                    continue
                before = int(unit["count"])
                removed = min(before, counts[uid])
                if removed:
                    counts[uid] -= removed
                    unit["count"] = before - removed
                    changes.append(f"{name} {before} → {unit['count']}")
        if changes:
            result[city] = data, " · ".join(changes)
    return result
