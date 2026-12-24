"""N-423: readings of the world shared among the organizations that take part.

Taking part is a choice of each organization and works both ways: who offers its readings also receives the others'.
One place decides what crosses from one organization to another, and nothing about who spied does:

- only a successful reading, still valid, of a mission that describes the target;
- never of a city or player of an organization that takes part;
- never a stock that someone raided after it was read.

`readings` answers what is known of a target; its rows may be another organization's, so a page never shows their
account, spies, job or text. `received` gives those rows already without any of it.
"""
from __future__ import annotations

from django.core.cache import cache
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

MISSIONS = (3, 5, 6, 7, 26)              # research, warehouse, garrison, troops and fleets, inventions
STOCK = 5
OURS_CACHE_SECONDS = 10 * 60
SAFE_FIELDS = ("pk", "target_city_id", "target_city_name", "target_x", "target_y", "target_owner", "target_owner_id",
               "mission_id", "mission_name", "result_status", "data_json", "created_at", "expires_at")


def succeeded() -> Q:
    return Q(result_status__icontains="sucesso") | Q(result_status__icontains="success")


def takes_part(organization) -> bool:
    from apps.orgs.models import OrganizationPreferences

    return organization is not None and OrganizationPreferences.objects.filter(
        organization=organization, organization__active=True, share_readings=True, share_blocked=False).exists()


def is_blocked(organization) -> bool:
    from apps.orgs.models import OrganizationPreferences

    return organization is not None and OrganizationPreferences.objects.filter(organization=organization, share_blocked=True).exists()


def set_blocked(organization, blocked: bool) -> None:
    """The administrator takes an organization out of the sharing, or lets it back in. Its own choice is kept."""
    from apps.orgs.services import preferences_of
    from apps.worldintel.views import targets_changed

    choice = preferences_of(organization)
    news(organization)                                   # whoever received from it works the page out again
    choice.share_blocked = bool(blocked)
    choice.save(update_fields=["share_blocked", "updated_at"])
    news(organization)
    targets_changed(organization)


def partners(organization) -> list:
    """The other organizations that take part; empty when this one does not."""
    from apps.orgs.models import OrganizationPreferences

    if not takes_part(organization):
        return []
    return list(OrganizationPreferences.objects.filter(share_readings=True, share_blocked=False, organization__active=True)
                .exclude(organization=organization).values_list("organization_id", flat=True))


def _characters(organizations, server_id: str) -> list:
    from apps.accounts.models import GameAccount

    return list(GameAccount._base_manager.filter(account__organization__in=organizations, server_id=server_id)
                .values_list("pk", flat=True))


def _members(server_id: str) -> tuple[list, list]:
    """(city ids, player names) of everybody that takes part in this world."""
    key = f"shared-readings-members:{server_id}"
    found = cache.get(key)
    if found is None:
        from apps.accounts.models import GameAccount
        from apps.game.models import AccountSnapshot

        there = {"account__organization__preferences__share_readings": True, "account__organization__preferences__share_blocked": False}
        names = GameAccount._base_manager.filter(server_id=server_id, **there).values_list("name", flat=True)
        snapshots = AccountSnapshot._base_manager.filter(game_account__server_id=server_id, **there).values_list("cities", flat=True)
        cities = {str(city.get("id")) for row in snapshots for city in row or [] if isinstance(city, dict) and city.get("id")}
        found = (sorted(cities), sorted({name for name in names if name}))
        cache.set(key, found, OURS_CACHE_SECONDS)
    return found


def _offered(others, server_id: str) -> Q:
    from apps.combat.models import CombatReport

    cities, names = _members(server_id)
    raided = CombatReport._base_manager.filter(
        target_city_id=OuterRef("target_city_id"), combat_date__gt=OuterRef("created_at"), total_loot__gt=0,
        game_account__server_id=server_id, game_account__account__organization__in=others)
    return (Q(game_account__in=_characters(others, server_id), mission_id__in=MISSIONS, expires_at__gt=timezone.now())
            & succeeded() & ~Q(target_city_id__in=cities) & ~Q(target_owner__in=names)
            & (~Q(mission_id=STOCK) | ~Exists(raided)))


def readings(organization, server_id: str):
    """Everything this organization knows of the targets of a world: its own reports, and what it receives."""
    from apps.espionage.models import SpyReport

    known = Q(game_account__account__organization=organization, game_account__server_id=server_id)
    others = partners(organization)
    if others:
        known = Q(game_account__in=_characters([organization], server_id)) | _offered(others, server_id)
    return SpyReport._base_manager.filter(known)


def received(organization, server_id: str, **filters) -> list:
    """Only what came from the others, newest first, without anything of who spied (never saved)."""
    from apps.espionage.models import SpyReport

    others = partners(organization)
    if not others:
        return []
    rows = SpyReport._base_manager.filter(_offered(others, server_id), **filters).order_by("-created_at").values(*SAFE_FIELDS)
    found = [SpyReport(**row) for row in rows]
    for report in found:
        report.shared = True
    return found


def being_read(organization, server_id: str) -> set[str]:
    """Cities another organization is spying right now: this one waits for the reading instead of going too."""
    import json

    from apps.jobs.models import Job

    others = partners(organization)
    if not others:
        return set()
    cities = set()
    for raw in Job._base_manager.filter(action_code=15, status__in=("queued", "running", "scheduled"),
                                        game_account__in=_characters(others, server_id)).values_list("inputs_json", flat=True):
        try:
            cities.add(str(json.loads(raw or "{}").get("target_city_id") or ""))
        except (ValueError, AttributeError):
            continue
    return cities - {""}


def news(organization) -> None:
    """New readings arrived: the Targets page of whoever receives them is worked out again."""
    from apps.accounts.models import GameAccount
    from apps.orgs.models import Organization
    from apps.worldintel.views import targets_changed

    worlds = GameAccount._base_manager.filter(account__organization=organization).values_list("server_id", flat=True).distinct()
    cache.delete_many([f"shared-readings-members:{server_id}" for server_id in worlds])
    for other in Organization.objects.filter(pk__in=partners(organization)):
        targets_changed(other)


def summary(organization, server_ids) -> dict:
    """The card of the espionage page: is it on, and how many valid readings came and are offered."""
    on, others = takes_part(organization), partners(organization)
    from apps.espionage.models import SpyReport

    came = offered = 0
    for server_id in server_ids if on else ():
        if others:
            came += SpyReport._base_manager.filter(_offered(others, server_id)).count()
        offered += SpyReport._base_manager.filter(_offered([organization], server_id)).count()
    return {"on": on, "blocked": is_blocked(organization), "received": came, "offered": offered}
