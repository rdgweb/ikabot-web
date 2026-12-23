"""Compact map index, with city details fetched only for visible rows."""
import re

from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot
from apps.jobs.services.eligibility import enabled_game_accounts
from apps.worldintel.models import WorldDumpCity, WorldDumpIsland


def presence(dump, selected):
    if not dump.game_account_id:
        return set(), set()
    accounts = GameAccount.objects.filter(
        enabled_game_accounts(), account__organization_id=dump.account.organization_id,
        server_id=dump.game_account.server_id,
    )
    if selected:
        accounts = accounts.filter(pk=selected.pk)
    own = set()
    current = set()
    for cities, embassy_tag, alliance in AccountSnapshot.objects.filter(game_account__in=accounts).values_list(
            "cities", "base_snapshot__embassy__tag", "base_snapshot__alliance"):
        own.update(str(c["id"]) for c in cities or [] if isinstance(c, dict) and c.get("id"))
        # the alliance the character is in now: the collection may be older than joining it
        tag = embassy_tag or (alliance.get("tag") if isinstance(alliance, dict) else "")
        tag = str(tag or "").strip().strip("[]").strip()
        if tag:
            current.add(tag)
    tags = set(WorldDumpCity.objects.filter(
        dump=dump, type="city", game_city_id__in=own,
    ).exclude(ally_tag="").order_by().values_list("ally_tag", flat=True).distinct())
    return own, tags | current


def index(dump, selected):
    # A replacement updates the dump inside the same transaction as the city rows.
    revision = dump.updated_at.isoformat()
    key = f"atlas:2:{dump.pk}:{revision}:{timezone.get_current_timezone_name()}"
    rows = cache.get(key)
    if rows is None:
        free = dict(WorldDumpCity.objects.filter(
            dump=dump, type="buildplace",
        ).order_by().values("island_id").annotate(total=Count("pk")).values_list("island_id", "total"))
        rows = [
            [pk, sid, x, y, name, kind, level, wood, god, gl, int(helios), free.get(pk, 0),
             timezone.localtime(at).strftime("%Y-%m-%d %H:%M") if at else ""]
            for pk, sid, x, y, name, kind, level, wood, god, gl, helios, at in
            WorldDumpIsland.objects.filter(dump=dump).order_by().values_list(
                "pk", "island_id", "x", "y", "name", "resource_type", "resource_level",
                "wood_level", "miracle_type", "miracle_level", "helios_built", "refreshed_at",
            )
        ]
        cache.set(key, rows, 600)
    own, tags = presence(dump, selected)
    mine, allies = set(), set()
    if own:
        nearby = WorldDumpCity.objects.filter(dump=dump, type="city").filter(
            Q(game_city_id__in=own) | Q(ally_tag__in=tags)
        )
        for island, city in nearby.order_by().values_list("island_id", "game_city_id"):
            (mine if city in own else allies).add(island)
    return {"revision": revision, "rows": rows, "mine": sorted(mine), "allies": sorted(allies),
            "own": sorted(own), "tags": sorted(tags)}


def city_rows(dump, ids):
    cities = WorldDumpCity.objects.filter(
        dump=dump, island_id__in=ids, type="city",
    ).order_by("island_id", "position")
    return list(cities.values_list("island_id", "game_city_id", "name", "level", "owner_name", "ally_tag"))


def find(dump, text):
    text = text.strip()[:128]
    islands = WorldDumpIsland.objects.filter(dump=dump)
    coords = re.fullmatch(r"\[?\s*(\d{1,3})\s*:\s*(\d{1,3})\s*\]?", text)
    if coords:
        islands = islands.filter(x=int(coords[1]), y=int(coords[2]))
    elif text:
        owners = WorldDumpCity.objects.filter(dump=dump, type="city").filter(
            Q(name__icontains=text) | Q(owner_name__icontains=text) | Q(ally_tag__icontains=text)
        ).order_by().values("island_id")
        islands = islands.filter(Q(name__icontains=text) | Q(miracle_name__icontains=text) | Q(pk__in=owners))
    return list(islands.order_by().values_list("pk", flat=True))



def exclusion_options(dump, text: str, limit: int = 8) -> dict:
    """Alliances and players that have targets (inactive cities) in this collection, for the map's "leave out"."""
    from django.db.models import Count

    from apps.worldintel.models import WorldDumpCity

    text = (text or "").strip()[:40]
    targets = WorldDumpCity.objects.filter(dump=dump, type="city", state="inactive")
    if not text:
        return {"tags": [], "players": []}
    tags = (targets.exclude(ally_tag="").filter(ally_tag__icontains=text).values("ally_tag")
            .annotate(n=Count("pk")).order_by("-n", "ally_tag")[:limit])
    players = (targets.exclude(owner_id="").filter(owner_name__icontains=text)
               .values("owner_id", "owner_name", "ally_tag").annotate(n=Count("pk"))
               .order_by("-n", "owner_name")[:limit])
    return {"tags": [(t["ally_tag"], t["n"]) for t in tags],
            "players": [(p["owner_id"], p["owner_name"], p["ally_tag"], p["n"]) for p in players]}
