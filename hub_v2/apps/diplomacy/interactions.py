"""N-377: may this character deal with that player now? One answer for every job that deals with other players.

Rule (game administration, forum 28/10/2022 and 20/12/2022; BR IP sharing tutorial, 13/12/2023): characters
that share IP may not deal with the same player AT THE SAME TIME (trade, military, piracy, fleets, spies). The
second one may start once nothing links the first one to that player any more: no spy stationed, on the way or
coming back, no fleet or army going or returning, no goods on the way.

Two sources, both checked:
- what the game shows: the last reading of every hideout (SafehouseReading) and of the military advisor
  (AccountSnapshot.movements) of the other characters of the group;
- what the jobs recorded when they sent something (PlayerInteraction, open until a fresh reading shows nothing
  linked any more, or until its ceiling).

    verdicts = check_many(ga, cities=[...])     # or players=[...]; one answer per key
    start(ga, "spy", city_id=..., job=...)      # movement sent
    refused(ga, city_id=..., message=...)       # the game said no
    reconcile(ga)                               # after each reading: closes what nothing links any more
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_tz

from django.utils import timezone

# ceiling of a recorded movement nobody saw end (agent stopped, readings missing...), by kind
CEILING = {"spy": timedelta(hours=12), "attack": timedelta(hours=24), "pillage": timedelta(hours=24),
           "piracy": timedelta(hours=4), "trade": timedelta(hours=12), "transport": timedelta(hours=12),
           "other": timedelta(hours=6)}
REFUSAL_RETRY = timedelta(hours=1)        # refused and nothing known holds the player: try again after this
SEEN_RECHECK = timedelta(minutes=30)      # held by what a reading shows (no end known): look again after this
FRESH_AFTER = timedelta(seconds=60)       # a reading only proves something about a movement sent before it
READING_MAX_AGE = timedelta(hours=24)     # a reading older than this proves nothing (no job reads that place any more)
REFUSAL_TEXTS = ("partilha de ip", "ip sharing", "ip-sharing")


@dataclass
class Verdict:
    ok: bool
    code: str = "ok"            # ok | own | same_group | friend | partner_busy | refused
    reason: str = ""
    by: str = ""                # the character holding the player
    until: datetime | None = None
    player_id: str = ""
    player: str = ""

    def as_dict(self) -> dict:
        return {"ok": self.ok, "code": self.code, "reason": self.reason, "by": self.by,
                "until": self.until.isoformat() if self.until else None,
                "player_id": self.player_id, "player": self.player}


def is_refusal(message: str) -> bool:
    text = str(message or "").casefold()
    return any(t in text for t in REFUSAL_TEXTS)


def _dump(ga):
    from apps.worldintel.models import WorldDump

    return (WorldDump._base_manager.filter(account__organization_id=ga.account.organization_id,
                                           game_account__server_id=ga.server_id, status="complete")
            .order_by("-captured_at").only("pk").first())


def owners_of(ga, city_ids) -> dict[str, tuple[str, str]]:
    """game city id -> (owner player id, owner name), from the newest complete dump of the world."""
    from apps.worldintel.models import WorldDumpCity

    ids = sorted({str(c) for c in city_ids if str(c or "").strip()})
    dump = _dump(ga) if ids else None
    if not dump:
        return {}
    return {c.game_city_id: (c.owner_id, c.owner_name) for c in
            WorldDumpCity._base_manager.filter(dump=dump, game_city_id__in=ids).only("game_city_id", "owner_id", "owner_name")}


def players_by_name(ga, names) -> dict[str, tuple[str, str]]:
    """owner name (casefold) -> (player id, name), from the newest complete dump of the world. Spies on the way or
    coming back are listed by the hideout with the player's name only, without the city id."""
    from apps.worldintel.models import WorldDumpCity

    from functools import reduce
    from operator import or_
    from django.db.models import Q

    raw = {str(n).strip() for n in names if str(n or "").strip()}
    wanted = {n.casefold() for n in raw}
    dump = _dump(ga) if wanted else None
    if not dump:
        return {}
    out = {}
    match = reduce(or_, (Q(owner_name__iexact=n) for n in raw))
    for owner_id, owner_name in (WorldDumpCity._base_manager.filter(match, dump=dump).exclude(owner_id="")
                                 .values_list("owner_id", "owner_name").distinct()):
        key = str(owner_name or "").strip().casefold()
        if key in wanted:
            out[key] = (owner_id, owner_name)
    return out


def link_players(ga, links) -> list[str]:
    """The player id behind each link: by the city id when there is one, by the owner's name otherwise."""
    by_city = owners_of(ga, [l["city_id"] for l in links])
    by_name = players_by_name(ga, [l["owner"] for l in links if l["city_id"] not in by_city])
    return [(by_city.get(l["city_id"]) or by_name.get(str(l["owner"] or "").strip().casefold()) or ("", ""))[0]
            for l in links]


def cities_of(ga, player_ids) -> dict[str, set]:
    from apps.worldintel.models import WorldDumpCity

    ids = sorted({str(p) for p in player_ids if str(p or "").strip()})
    dump = _dump(ga) if ids else None
    out: dict[str, set] = {p: set() for p in ids}
    if dump:
        for c in WorldDumpCity._base_manager.filter(dump=dump, owner_id__in=ids).only("game_city_id", "owner_id"):
            out[c.owner_id].add(c.game_city_id)
    return out


def group_ids(ga) -> set[str]:
    """Player ids of the character and of everyone it shares IP with (the game's own options screen)."""
    from .models import IPSharingSnapshot

    ids = {str(ga.lobby_account_id)} if ga.lobby_account_id else set()
    snap = IPSharingSnapshot._base_manager.filter(game_account=ga).only("peers").first()
    for peer in (snap.peers if snap else None) or []:
        if isinstance(peer, dict) and peer.get("player_id") and peer.get("state", "active") == "active":
            ids.add(str(peer["player_id"]))
    return ids


def _group_accounts(ga, group):
    from apps.accounts.models import GameAccount

    ids = [int(i) for i in group if str(i).isdigit()]
    return list(GameAccount._base_manager.filter(server_id=ga.server_id, lobby_account_id__in=ids)
                .select_related("account"))


def _ts(raw):
    try:
        return datetime.fromtimestamp(int(raw), tz=dt_tz.utc) if raw else None
    except (TypeError, ValueError, OSError):
        return None


def seen_links(accounts) -> list[dict]:
    """What the game showed of these characters: one entry per spy group or movement touching another city.
    {account, city_id, owner (name, may be empty), kind, ends (datetime or None), read_at}"""
    from apps.espionage.models import SafehouseReading
    from apps.game.models import AccountSnapshot

    accounts = list(accounts)
    oldest = timezone.now() - READING_MAX_AGE
    own_cities = {str(c.get("id")) for snap in AccountSnapshot._base_manager.filter(game_account__in=accounts).only("cities")
                  for c in (snap.cities or []) if isinstance(c, dict)}
    out = []
    for r in (SafehouseReading._base_manager.filter(game_account__in=accounts, read_at__gte=oldest)
              .only("game_account_id", "groups", "read_at")):
        for g in r.groups or []:
            if isinstance(g, dict) and int(g.get("count_in_use") or 0) > 0:
                out.append({"account": r.game_account_id, "city_id": str(g.get("target_city_id") or ""),
                            "owner": str(g.get("owner") or ""), "kind": "spy",
                            "ends": _ts(g.get("return_timestamp")) if not g.get("is_waiting") else None, "read_at": r.read_at})
    for snap in AccountSnapshot._base_manager.filter(game_account__in=accounts).only("game_account_id", "movements"):
        mv = snap.movements or {}
        read_at = _ts(mv.get("captured_at"))
        if not read_at or read_at < oldest:
            continue
        for d in mv.get("movement_details") or []:
            if not isinstance(d, dict) or not d.get("is_own"):
                continue
            for side in ("target", "origin"):
                city = str((d.get(side) or {}).get("cityId") or "")
                if city and city not in own_cities:
                    out.append({"account": snap.game_account_id, "city_id": city,
                                "owner": str((d.get(side) or {}).get("avatarName") or ""), "kind": "movement",
                                "ends": _ts(d.get("event_time")), "read_at": read_at})
    return out


def _allied(ga, city_ids) -> set[str]:
    """The cities, of those given, that the newest map shows in the alliance of this character."""
    from apps.piracy.ranking import alliance_of
    from apps.worldintel.models import WorldDumpCity
    from apps.worldintel.services.shared_map import newest

    organization = ga.account.organization
    dump = newest(organization, ga.server_id)
    tag = alliance_of(dump, organization, ga.server_id).get(ga.pk)
    return set(WorldDumpCity._base_manager.filter(dump=dump, ally_tag=tag, game_city_id__in=list(city_ids))
               .values_list("game_city_id", flat=True)) if tag else set()


def check_many(ga, *, players=(), cities=(), now=None, attack=False, allies=False) -> dict[str, Verdict]:
    """One verdict per key given (player id or city id). `attack` (raid, spies, piracy): a friend is refused (N-412);
    trading with a friend or stationing troops there stays allowed. `allies` (piracy, N-455): so is a city of the
    alliance this character is in."""
    from apps.accounts.models import GameAccount
    from .models import PlayerInteraction

    now = now or timezone.now()
    city_keys = [str(c).strip() for c in cities if str(c or "").strip()]
    player_keys = [str(p).strip() for p in players if str(p or "").strip()]
    resolved = owners_of(ga, city_keys)
    key_player = {k: k for k in player_keys}
    key_player.update({c: resolved.get(c, ("", ""))[0] for c in city_keys})
    names = {resolved[c][0]: resolved[c][1] for c in resolved}
    out = {k: Verdict(True, player_id=p, player=names.get(p, "")) for k, p in key_player.items()}
    wanted = {p for p in key_player.values() if p}
    if not wanted:
        return out
    group = group_ids(ga)
    ours = {str(i) for i in GameAccount._base_manager.filter(account__organization_id=ga.account.organization_id,
                                                              server_id=ga.server_id).values_list("lobby_account_id", flat=True)}
    partners = [a for a in _group_accounts(ga, group) if a.pk != ga.pk]
    partner_names = {a.pk: a.name for a in partners}
    busy: dict[str, Verdict] = {}

    def hold(player, verdict):
        current = busy.get(player)
        if current is None or (current.code == "refused" and verdict.code == "partner_busy"):
            busy[player] = verdict

    for row in (PlayerInteraction._base_manager
                .filter(server_id=ga.server_id, target_player_id__in=wanted, ended_at__isnull=True, until__gt=now,
                        game_account_id__in=[ga.pk] + list(partner_names))
                .order_by("-started_at")):
        if row.kind == row.REFUSED and row.game_account_id == ga.pk:
            hold(row.target_player_id, Verdict(False, "refused", "O jogo recusou por partilha de IP", ga.name, row.until))
        elif row.kind != row.REFUSED and row.game_account_id != ga.pk:
            hold(row.target_player_id, Verdict(False, "partner_busy", "Outra conta da partilha de IP está com este jogador",
                                               partner_names[row.game_account_id], row.until))
    if partners:
        links = seen_links(partners)
        for link, player in zip(links, link_players(ga, links)):
            if player in wanted:
                until = link["ends"] if link["ends"] and link["ends"] > now else now + SEEN_RECHECK
                hold(player, Verdict(False, "partner_busy", "Outra conta da partilha de IP está com este jogador",
                                     partner_names[link["account"]], until))
    mates = set()
    if attack:
        from apps.worldintel.services.marks import friends
        mates = friends(ga.account.organization, ga.server_id)[0]
    own_alliance = _allied(ga, city_keys) if allies else set()
    for key, player in key_player.items():
        if not player:
            continue
        if player in ours:
            out[key] = Verdict(True, "own", player_id=player, player=names.get(player, ""))
        elif player in group:
            out[key] = Verdict(False, "same_group", "Partilha de IP com este jogador", player_id=player, player=names.get(player, ""))
        elif player in mates:
            out[key] = Verdict(False, "friend", "Este jogador é seu amigo", player_id=player, player=names.get(player, ""))
        elif key in own_alliance:
            out[key] = Verdict(False, "friend", "Este jogador é da aliança desta conta", player_id=player, player=names.get(player, ""))
        elif player in busy:
            v = busy[player]
            out[key] = Verdict(False, v.code, v.reason, v.by, v.until, player, names.get(player, ""))
    return out


def check(ga, *, player=None, city=None, now=None) -> Verdict:
    key = str(city or player or "").strip()
    if not key:
        return Verdict(True)
    return check_many(ga, players=[player] if player and not city else [], cities=[city] if city else [], now=now)[key]


def _player(ga, player_id, city_id):
    if player_id:
        return str(player_id), ""
    owner = owners_of(ga, [city_id]).get(str(city_id or ""))
    return (owner[0], owner[1]) if owner else ("", "")


def start(ga, kind, *, player_id=None, city_id=None, name="", job=None, at=None, until=None, message=""):
    from .models import PlayerInteraction

    player, owner_name = _player(ga, player_id, city_id)
    if not player or player in {str(ga.lobby_account_id)}:
        return None
    at = at or timezone.now()
    job_id = getattr(job, "pk", job) or None
    if job_id and kind != "refused":
        PlayerInteraction._base_manager.filter(game_account=ga, job_id=job_id, target_player_id=player,
                                               ended_at__isnull=True).exclude(kind="refused").update(ended_at=at)
    return PlayerInteraction._base_manager.create(
        game_account=ga, server_id=ga.server_id, target_player_id=player, target_name=str(name or owner_name)[:128],
        kind=kind, started_at=at, until=until or at + CEILING.get(kind, CEILING["other"]),
        job_id=job_id, message=str(message or "")[:255])


def refused(ga, *, player_id=None, city_id=None, name="", message="", job=None, now=None):
    """The game said no: wait while a partner holds the player (or REFUSAL_RETRY if nothing known holds it).
    The message keeps who held it and since when, to check the rule against real cases."""
    now = now or timezone.now()
    player, owner_name = _player(ga, player_id, city_id)
    if not player:
        return None
    verdict = check_many(ga, players=[player], now=now)[player]
    held = verdict.code == "partner_busy"
    until = verdict.until if held and verdict.until else now + REFUSAL_RETRY
    note = f" · com {verdict.by}" if held else " · nada conhecido com ele"
    return start(ga, "refused", player_id=player, name=name or owner_name, job=job, at=now, until=until,
                 message=str(message or "")[:200] + note)


def reconcile(ga, *, now=None) -> int:
    """After a reading of this character: close every recorded movement that nothing links any more. A reading
    only counts when it was taken after the movement was sent; without one, the movement stays (until its ceiling)."""
    from apps.espionage.models import SafehouseReading
    from apps.game.models import AccountSnapshot
    from .models import PlayerInteraction

    now = now or timezone.now()
    rows = list(PlayerInteraction._base_manager.filter(game_account=ga, ended_at__isnull=True, until__gt=now)
                .exclude(kind="refused"))
    if not rows:
        return 0
    snap = AccountSnapshot._base_manager.filter(game_account=ga).only("movements").first()
    moves_at = _ts(((snap.movements if snap else None) or {}).get("captured_at"))
    hideouts_at = max(SafehouseReading._base_manager.filter(game_account=ga).values_list("read_at", flat=True), default=None)
    links = seen_links([ga])
    linked = set(link_players(ga, links))
    closed = 0
    for row in rows:
        if row.target_player_id in linked:
            continue
        fresh_moves = moves_at and moves_at >= row.started_at + FRESH_AFTER
        fresh_hideouts = hideouts_at and hideouts_at >= row.started_at + FRESH_AFTER
        if fresh_moves and (row.kind != "spy" or fresh_hideouts):
            row.ended_at = now
            row.save(update_fields=["ended_at", "updated_at"])
            closed += 1
    return closed


def pick(game_accounts, *, player_id=None, city_id=None, now=None) -> list:
    """Characters that may take this player, best first: whoever already deals with it keeps it (the game lets the
    same character go on; one character per player also makes checking easier), then everyone else allowed."""
    from .models import PlayerInteraction

    now = now or timezone.now()
    candidates = list(game_accounts)
    if not candidates:
        return []
    player, _ = _player(candidates[0], player_id, city_id)
    allowed = [ga for ga in candidates if check(ga, player=player, now=now).ok]
    holders = set(PlayerInteraction._base_manager.filter(
        game_account__in=allowed, target_player_id=player, ended_at__isnull=True, until__gt=now,
    ).exclude(kind="refused").values_list("game_account_id", flat=True))
    return sorted(allowed, key=lambda ga: ga.pk not in holders)
