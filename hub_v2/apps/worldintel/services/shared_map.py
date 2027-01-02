"""N-423: one map per world for the organizations that share their readings.

The newest complete region map of a world serves everybody that takes part, instead of one copy of some 50 thousand
cities for each. Whoever receives it never sees whose it is: `neutral` puts one of the reader's own characters in place
of the account that made it. The rows of the map itself (islands, cities, players) say nothing about who read them, and
the organization scope lets them through by the ids `shared_ids` gives.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

REGION = "region"
FRESH_FOR = timedelta(days=30)           # while the shared map is newer than this, nobody needs to make another


def _region(organizations, servers=None):
    from apps.worldintel.models import WorldDump

    maps = WorldDump._base_manager.filter(account__organization__in=organizations, scope_mode=REGION, status="complete")
    return maps if servers is None else maps.filter(game_account__server_id__in=servers)


def shared_ids(organization) -> dict[str, object]:
    """{world: map} of the maps other organizations offer that are newer than this one's own."""
    from apps.accounts.models import GameAccount
    from apps.espionage.services.sharing import partners

    others = partners(organization)
    if not others:
        return {}
    servers = set(GameAccount._base_manager.filter(account__organization=organization).values_list("server_id", flat=True))
    newest: dict[str, tuple] = {}
    for organizations, mine in ((others, False), ([organization], True)):
        for pk, server, at in _region(organizations, servers).values_list("pk", "game_account__server_id", "captured_at"):
            if server not in newest or at > newest[server][0]:
                newest[server] = (at, pk, mine)
    return {server: pk for server, (_at, pk, mine) in newest.items() if not mine}


def rows_of(organization, prefix: str = "dump__") -> Q:
    """The rows of maps this organization may read: its own, and the shared ones."""
    return Q(**{f"{prefix}account__organization": organization}) | Q(**{f"{prefix}pk__in": list(shared_ids(organization).values())})


def neutral(dump, organization):
    """A shared map as its reader sees it. Never saved."""
    from apps.accounts.models import GameAccount

    server = dump.game_account.server_id
    reader = GameAccount._base_manager.filter(account__organization=organization, server_id=server).select_related(
        "account").order_by("-active", "created_at").first()
    if reader is None:
        return None
    dump.game_account, dump.account = reader, reader.account
    dump.title, dump.filters_json, dump.source_job_id, dump.shared = "Mapa compartilhado", {}, None, True
    return dump


def _load(pk, organization):
    from apps.worldintel.models import WorldDump

    dump = WorldDump._base_manager.select_related("game_account").filter(pk=pk).first()
    return neutral(dump, organization) if dump else None


def shared_maps(organization, server_id: str = "") -> list:
    found = [_load(pk, organization) for server, pk in shared_ids(organization).items() if not server_id or server == server_id]
    return sorted(filter(None, found), key=lambda dump: dump.captured_at, reverse=True)


def shared_map(organization, pk):
    """That shared map, when this organization may read it."""
    return _load(pk, organization) if str(pk) in {str(found) for found in shared_ids(organization).values()} else None


def newest(organization, server_id: str, own=None):
    """The map this organization uses in a world: the shared one while it is the newest, else its own (`own`: the one
    already picked among its own)."""
    from apps.worldintel.models import WorldDump

    shared = shared_ids(organization).get(server_id)
    if shared:
        return _load(shared, organization)
    if own is not None:
        return own
    return _whole(WorldDump._base_manager.filter(account__organization=organization, game_account__server_id=server_id).select_related(
        "account", "game_account"))


def _whole(maps):
    """The newest finished map. One still being read lacks most of the world for hours (the members of the alliances that
    are friends among it), so it only serves while there is no other."""
    maps = maps.order_by("-captured_at")
    return maps.filter(status="complete").first() or maps.first()


def in_use(server_id: str):
    """The map of a world for whoever is asking (the page or the agent of an organization)."""
    from apps.orgs.scope import current_organization
    from apps.worldintel.models import WorldDump

    organization = current_organization()
    if organization is not None:
        return newest(organization, server_id)
    return _whole(WorldDump.objects.filter(game_account__server_id=server_id))


def why_not_another(organization, server_id: str) -> str:
    """Why a new region map of this world is not needed ("" when it is)."""
    dump = _load(shared_ids(organization).get(server_id), organization)
    if dump is None or dump.captured_at < timezone.now() - FRESH_FOR:
        return ""
    return f"O mapa compartilhado deste mundo é de {timezone.localtime(dump.captured_at):%d/%m/%Y} e já está em Inteligência."
