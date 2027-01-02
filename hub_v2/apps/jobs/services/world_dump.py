"""N-471: from which town a world map is read. The game shows the pirate fortresses of the others only to a character that
has one itself, whatever its level."""
from __future__ import annotations

from apps.accounts.avatars import avatar_url, initials
from apps.accounts.models import GameAccount
from apps.game.models import AccountSnapshot

FORTRESS = ("piratefortress", "pirate_fortress", "piratefort")


def fortress_town(cities) -> dict | None:
    """{name, level} of the town with the highest fortress."""
    found = [{"name": str(c.get("name") or ""), "level": int(b.get("level") or 0)} for c in cities or [] if isinstance(c, dict)
             for b in c.get("buildings") or [] if isinstance(b, dict) and str(b.get("building") or "").lower() in FORTRESS]
    return max((f for f in found if f["level"]), key=lambda f: f["level"], default=None)


def readers(game_account, chosen=None) -> dict:
    """The characters that will read the map, and the others of the same world that see the fortresses, highest first."""
    if game_account is None:
        return {"chosen": [], "others": []}
    picked = {str(pk) for pk in chosen or []} | {str(game_account.pk)}
    mates = GameAccount.objects.filter(account__organization_id=game_account.account.organization_id, active=True)
    towns = {s.game_account_id: s.cities for s in AccountSnapshot.objects.filter(game_account__in=mates).only("game_account_id", "cities")}
    cards = [{"ga": ga, "avatar": avatar_url(ga), "initials": initials(ga.name), "known": bool(towns.get(ga.pk)),
              "town": fortress_town(towns.get(ga.pk)), "on": str(ga.pk) in picked} for ga in mates]
    worlds = {c["ga"].server_id for c in cards if c["on"]}
    others = [c for c in cards if not c["on"] and c["town"] and c["ga"].server_id in worlds]
    return {"chosen": sorted((c for c in cards if c["on"]), key=lambda c: (bool(c["town"]), c["ga"].name.casefold())),
            "others": sorted(others, key=lambda c: (-c["town"]["level"], c["ga"].name.casefold()))[:6],
            "blind": any(c["on"] and c["known"] and not c["town"] for c in cards)}
