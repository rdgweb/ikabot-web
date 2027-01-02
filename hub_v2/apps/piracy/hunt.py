"""N-441: the place each account keeps in the ranking of capture points, and the special raid cycle.

The hub decides, since it has the list of the day (what all the accounts read, put together), the map and every account
of the organization; the agent carries the orders out and checks the game before each one. What was measured in the game:
a raid takes 10 minutes for each island of distance (5 on the same island) and as long to come back; a fortress reaches
one island for each level; converted points only leave when the conversion ends (156 s + 7 s for each crew); an account
with some 7,000 points gets 1,400 of crew strength; the points belong to the account, not to the town.
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.jobs.services.log_lines import why

from .models import PiracyColony, PiracyPrize, PiracyRaid, PiracyRank

logger = logging.getLogger(__name__)

ROUND_DAYS = 21
BONUS_CREW = 1400                              # that holding BONUS_POINTS gives
WINDOW_UP, WINDOW_DOWN = 4, 5                 # the places an account sees above and below its own
GOALS = (5, 15, 25, 35, 45)                   # five accounts there see the 50 that win a prize
FACTOR = 10                                   # points for each crew strength
BONUS_POINTS = 7000                           # below this the points held add no crew strength
LEAST = 100                                   # points: less than this is not worth a conversion
SLACK = 0.05                                  # above the place wanted by less than this: nothing to convert
FELL = 0.9                                    # less than this of what it had: it converted or was raided
ISLAND_MINUTES, SAME_ISLAND_MINUTES = 10, 5
SHIP_MINUTES = 20                             # a merchant ship takes this for each island
LIST_READY = timedelta(minutes=6)             # after the hour, until the game shows the new list
ONE_MORE_RAID = timedelta(hours=1)            # from the arrival of a colony to its raid back: it has to fit in the round
COLONY_WAIT = timedelta(hours=26)             # a colony ready and still without a raid waits for one more list
COLONY_LOST = timedelta(hours=12)             # the settlers should be there by now
FOUND_AGAIN = timedelta(hours=6)              # after a colony that did not leave
WAIT_AGAIN = timedelta(minutes=30)            # N-443: ships or citizens lacking, unless ships are seen coming back before that
WORKERS_AGAIN = timedelta(hours=1)            # the citizens grow back little by little
WORKERS_LOST = timedelta(days=3)
FORTRESS_TIME = timedelta(minutes=5)          # from the arrival of the settlers to a fortress of level 2, with the visits
STUCK = timedelta(hours=1)                    # the fortress of the colony stopped going up
LOOK_AGAIN = timedelta(minutes=10)
AIMED_SECONDS = 10 * 60                       # from the order until the agent says that the raid left
SPOTS, TRIED = 5, 12
STRONGER = (1.25, 1.5, 1.75, 2)               # N-483: how much more crew to go back with after one fight lost, two in a row, three, four or more
SOURCES = 4                                   # towns the agent looks at, the nearest first
# what leaves the town: 1,250 of wood to found it plus what the settlers take for the fortress of that level
COLONY_GOODS = {1: {"wood": 1950, "marble": 400}, 2: {"wood": 3050, "marble": 1000}}
# N-470: a marked player may ask for a higher fortress: the game's price of each level and how long it takes
LEVEL_GOODS = {3: {"wood": 1817, "marble": 1017}, 4: {"wood": 2737, "marble": 1570}, 5: {"wood": 3865, "marble": 2263},
               6: {"wood": 5240, "marble": 3126}, 7: {"wood": 6906, "marble": 4194}, 8: {"wood": 8917, "marble": 5509}}
LEVEL_MINUTES = {3: 13, 4: 21, 5: 32, 6: 45, 7: 61, 8: 81}
MARKED_LEVEL, MARKED_TOP = 4, max(LEVEL_GOODS)
MOBILE_LEVEL = 3                              # a town this small with the fortress was made to raid and is left afterwards
MAPS = 4                                      # the last maps of the world where its fortresses are looked for
SUPPLIERS = 6                                 # towns that may send what the next levels take
SUPPLY_LOST = timedelta(hours=24)             # waiting for ships or goods: after this the colony stays at the level it has
ALL_SLOTS = 9
DEFAULTS = {"place_control": False, "place_goal": 0, "hunt_enabled": False, "hunt_direct": False, "hunt_colonies": ALL_SLOTS,
            "hunt_fortress_level": 2, "hunt_min_points": 20000, "hunt_new_hours": 12, "hunt_steady_hours": 18,
            "hunt_travel_hours": 18, "hunt_crew": 1800, "hunt_convert": 100, "hunt_tries": 4, "hunt_rest_days": 3,
            "prize_athena": False, "prize_hours": 6}                                   # N-449: apps/piracy/prize.py
# level 2 takes 1,546 wood and 818 marble and some 2 minutes; a new town stores 2,500, and level 3 would take 3,363 wood
LIMITS = {"place_goal": (0, 100), "hunt_colonies": (0, ALL_SLOTS), "hunt_fortress_level": (1, 2),
          "hunt_min_points": (1000, 200000), "hunt_new_hours": (1, 48), "hunt_steady_hours": (1, 48),
          "hunt_travel_hours": (1, 48), "hunt_crew": (0, 50000), "hunt_convert": (0, 100), "hunt_tries": (1, 20),
          "hunt_rest_days": (1, 30), "prize_hours": (2, 20)}                         # Athena lasts one day


def options(inputs: dict) -> dict:
    """The job's settings of the place and of the special cycle, always complete and within the limits."""
    out = {}
    for key, default in DEFAULTS.items():
        value = inputs.get(key)
        if isinstance(default, bool):
            out[key] = default if value in (None, "") else str(value).strip().lower() in ("1", "true", "yes", "on")
            continue
        low, high = LIMITS[key]
        try:
            out[key] = max(low, min(high, int(value)))
        except (TypeError, ValueError):
            out[key] = default
    return out


# N-469: what a marked player may have of its own; every_days: from one raid to the next, whatever the lists say
OWN_RULES = {**{key: LIMITS[key] for key in ("hunt_min_points", "hunt_travel_hours", "hunt_crew", "hunt_tries", "hunt_rest_days")},
             "every_days": (2, ROUND_DAYS), "hunt_fortress_level": (2, MARKED_TOP)}


TOWN_NAME = 15                                # letters that the game takes


def town_name(value) -> str:
    """N-472: the name that the colony founded for a marked player gets in the game; "" keeps the one it is born with."""
    return " ".join(re.sub(r"[<>&\"\\]", "", str(value or "")).split())[:TOWN_NAME].strip()


def own_rules(data) -> dict:
    """Only the rules that were filled in, within the limits."""
    name = town_name(data.get("town_name")) if hasattr(data, "get") else ""
    out = {"town_name": name} if name else {}
    for key, (low, high) in OWN_RULES.items():
        try:
            out[key] = max(low, min(high, int(str(data.get(key)).replace(".", "").strip())))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def job_inputs(job) -> dict:
    data = job.inputs_json if job else None
    for _ in range(2):
        if isinstance(data, str):
            try:
                data = json.loads(data or "{}")
            except ValueError:
                data = {}
    return data if isinstance(data, dict) else {}


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def jobs_of(organization, server_id: str) -> dict:
    """{game account id: (game account, inputs)} of the piracy jobs that run or will run."""
    from apps.jobs.models import Job
    from apps.jobs.services.eligibility import enabled_game_accounts

    out = {}
    for job in (Job._base_manager.filter(enabled_game_accounts("game_account__"), action_code=17,
                                         status__in=("queued", "running", "scheduled"),
                                         game_account__account__organization=organization, game_account__server_id=server_id)
                .select_related("game_account__account").order_by("created_at")):
        out[job.game_account_id] = (job.game_account, job_inputs(job))
    return out


# ── the place in the ranking ───────────────────────────────────────────────────────────────────────────────────────

def spread(count: int) -> list[int]:
    """The places `count` accounts take to see the most of the list: from the 50th up, the first ones last."""
    if count <= len(GOALS):
        return list(GOALS[len(GOALS) - count:])
    return list(GOALS) + [GOALS[-1] + 10 * n for n in range(1, count - len(GOALS) + 1)]


def goals(jobs: dict, listed=()) -> dict:
    """{game account id: place}: the one chosen in the job, or one of the free ones — the most points, the best place.
    The points are those of the last list, so nobody swaps places with another account until the next one comes out."""
    scores = {row.player_name.casefold(): row.score for row in listed}
    fixed, auto = {}, []
    for ga_id, (ga, inputs) in jobs.items():
        chosen = options(inputs)
        if chosen["place_control"]:
            if chosen["place_goal"]:
                fixed[ga_id] = chosen["place_goal"]
            else:
                auto.append((-scores.get(ga.name.casefold(), 0), str(ga_id), ga_id))
    free = [place for place in spread(len(fixed) + len(auto)) if place not in fixed.values()]
    free = sorted(sorted(free, reverse=True)[:len(auto)])
    return {**fixed, **{item[2]: place for item, place in zip(sorted(auto), free)}}


def score_at(steps: dict[int, int], place: int) -> int | None:
    """The points of that place in the list; between two places seen, in proportion; None above all that was seen."""
    if place in steps:
        return steps[place]
    above = max((p for p in steps if p < place), default=None)
    below = min((p for p in steps if p > place), default=None)
    if above is None:
        return None
    if below is None:
        return int(steps[above] * (above / place) ** 0.7)
    part = (math.log(place) - math.log(above)) / (math.log(below) - math.log(above))
    return int(steps[above] * (max(1, steps[below]) / steps[above]) ** part) if steps[above] else 0


def wanted(steps: dict[int, int], place: int, list_at, ends) -> int | None:
    """The points that place should need in the NEXT list: the others go on gathering (as much a day as until now)."""
    now = score_at(steps, place)
    if now is None:
        return None
    days = ROUND_DAYS - (ends - list_at).total_seconds() / 86400
    return int(now * min(2.0, (days + 1) / days)) if days >= 1 else now


def place_step(points: int, want: int | None) -> tuple[str, int]:
    """(state, points to convert): climbing, there, or above it — then the surplus becomes crew."""
    if want is None or points < want * (1 - SLACK):
        return "climb", 0
    surplus = points - max(int(want * (1 + SLACK)), BONUS_POINTS)
    return ("above", surplus // FACTOR * FACTOR) if surplus >= LEAST else ("there", 0)


# ── who can be raided ──────────────────────────────────────────────────────────────────────────────────────────────

class Field:
    """What is known of one world at this moment: the last list, who each player is, where it is, who is spoken for."""

    def __init__(self, organization, server_id: str, now=None, looking: bool = False):
        from . import ranking

        self.now, self.looking = now or timezone.now(), looking
        self.organization, self.server_id = organization, server_id
        rows = list(PiracyRank._base_manager.filter(organization=organization, server_id=server_id,
                                                    round_ends__gt=self.now).order_by("list_at", "place"))
        self.ends = rows[-1].round_ends if rows else None
        rows = [r for r in rows if r.round_ends == self.ends]
        self.list_at = rows[-1].list_at if rows else None
        self.last_day = bool(rows) and self.ends - self.list_at <= timedelta(days=1)
        self.players: dict[str, list] = {}
        for r in rows:
            self.players.setdefault(r.avatar_id, []).append(r)
        self.listed = [r for r in rows if r.list_at == self.list_at]
        self.steps = {r.place: r.score for r in self.listed}
        self.dump = _newest_map(organization, server_id) if rows else None
        self.spots, self.towns, _near = ranking._world(self.dump, [seen[-1] for seen in self.players.values()], near=False)
        self.who = ranking.sides(organization, server_id, self.dump, self.towns) if rows else (lambda _row: "")
        self.tags = ranking.alliance_of(self.dump, organization, server_id) if rows else {}
        self.picked = ranking.picked(organization, server_id) if rows else (lambda _row: False)
        self.targeting = ranking.targeting(organization, server_id) if rows else (lambda _avatar, _name: (frozenset(), {}))
        self.places: dict[str, list] = {}                            # N-470: where the maps showed the fortresses of the marked players
        self.named: dict[str, str] = {}
        if self.dump is not None:
            self.look_at_map(self.dump)
        mine = {"game_account__account__organization": organization, "game_account__server_id": server_id}
        # when each player was last raided by one of the accounts: what a list older than that says of it no longer holds
        self.raided = {avatar_id: self.now if status == PiracyRaid.SENT else sent_at for avatar_id, status, sent_at in
                       PiracyRaid._base_manager.filter(**mine, sent_at__gte=self.now - timedelta(days=ROUND_DAYS)).order_by("sent_at")
                       .values_list("avatar_id", "status", "sent_at")}
        self.crew = None                                             # the crew of the account that is choosing, when it is known
        self.start = _round_start(self.ends) or self.now - timedelta(days=ROUND_DAYS)
        self.tried: dict[str, list] = {}                             # N-442: the raids of the round on each player, by any of the accounts
        for raid in PiracyRaid._base_manager.filter(**mine, status__in=(PiracyRaid.WON, PiracyRaid.LOST), sent_at__gte=self.start).order_by("sent_at"):
            raid.fought = fought(raid, self.players.get(raid.avatar_id) or [])
            self.tried.setdefault(raid.avatar_id, []).append(raid)
        self.held = dict(PiracyColony._base_manager.filter(**mine, status__in=PiracyColony.OPEN).values_list("avatar_id", "game_account_id"))

    def own(self, avatar_id: str) -> tuple[frozenset, dict]:
        """N-469: (the accounts chosen for the player, the rules of its own) when it is marked."""
        seen = self.players.get(avatar_id) or self.tried.get(avatar_id) or []
        return self.targeting(avatar_id, seen[-1].player_name if seen else self.named.get(avatar_id, ""))

    def look_at_map(self, dump) -> None:
        """N-470: the towns of the marked players where a map showed a fortress, and that are still theirs."""
        self.dump = dump
        for avatar_id, name, towns in fortress_towns(self.organization, self.server_id, dump):
            self.named[avatar_id], self.places[avatar_id] = name, towns
            for town in towns:
                self.towns.setdefault(town["game_city_id"], town)
                self.spots.setdefault(town["island_id"], (town["island__x"], town["island__y"]))

    def map_rows(self, game_account_id, chosen: dict, rows: list) -> list:
        """The marked players in the towns where the map showed a fortress, as lines of the list. Who is in it has to be one
        of `rows`; the points of who is not are not known."""
        listed, fit, out = {r.avatar_id for r in self.listed}, {r.avatar_id: r for r in rows}, []
        for avatar_id, towns in self.places.items():
            row = fit.get(avatar_id)
            if avatar_id in listed and row is None:
                continue
            for town in towns:
                if row is not None and town["game_city_id"] == row.city_id:
                    continue
                item = self.stand_in(avatar_id, town, row)
                if self.allowed(item, game_account_id, 0) and self.worth(avatar_id, game_account_id, chosen):
                    out.append(item)
        return out

    def stand_in(self, avatar_id: str, town: dict, row=None):
        item = PiracyRank(organization=self.organization, server_id=self.server_id, list_at=self.list_at, round_ends=self.ends,
                          read_at=row.read_at if row else self.list_at, avatar_id=avatar_id, player_name=self.named[avatar_id],
                          score=row.score if row else 0, place=row.place if row else 0, city_id=town["game_city_id"], island_id=town["island_id"])
        item.seen_at, item.unseen = town["at"], row is None
        return item

    def mobile(self, row) -> bool:
        return 0 < ((self.towns.get(row.city_id) or {}).get("level") or 0) <= MOBILE_LEVEL

    def top(self, row, chosen: dict) -> int:
        """The level that the fortress of a colony for that player may go up to."""
        level = chosen["hunt_fortress_level"]
        return max(level, self.own(row.avatar_id)[1].get("hunt_fortress_level", MARKED_LEVEL)) if self.picked(row) else level

    def ruled(self, avatar_id: str, chosen: dict) -> dict:
        """The settings of the account with what was decided for that player alone."""
        return {**chosen, **self.own(avatar_id)[1]}

    def rested(self, avatar_id: str):
        """When the player may be raided again, by its own rule; None when nothing keeps it."""
        every = self.own(avatar_id)[1].get("every_days")
        free = self.raided[avatar_id] + timedelta(days=every) if every and avatar_id in self.raided else None
        return free if free and free > self.now else None

    def enough(self, avatar_id: str, chosen: dict, crew: int) -> bool:
        return crew >= self.ruled(avatar_id, chosen)["hunt_crew"]

    def aim(self, avatar_id: str, game_account_id) -> bool:
        """Keeps the player for this account until the agent says that the raid left; False: another one was first."""
        if self.looking:                                             # a page: shows what would be, keeps nobody
            return True
        key = f"piracy441:aim:{self.organization.pk}:{self.server_id}:{avatar_id}"
        return cache.add(key, str(game_account_id), AIMED_SECONDS) or cache.get(key) == str(game_account_id)

    def spot(self, row):
        town = self.towns.get(row.city_id) or {}
        return self.spots.get(row.island_id) or ((town["island__x"], town["island__y"]) if town else None)

    def trend(self, row) -> str:
        """new (seen once), steady (seen before and not less since) or fell."""
        before = [r for r in self.players.get(row.avatar_id) or [] if r.list_at < row.list_at]
        if not before or getattr(row, "unseen", False):
            return "new"
        return "fell" if row.score < before[-1].score * FELL else "steady"

    def spared(self, row, game_account_id) -> bool:
        """Somebody this account does not raid. N-452: an ally is spared by the accounts of that alliance alone (and by one
        whose alliance is not known)."""
        who, tag = self.who(row), (self.towns.get(row.city_id) or {}).get("ally_tag")
        return bool(who) and not (who == "ally" and self.tags.get(game_account_id, tag) != tag)

    def allowed(self, row, game_account_id, minimum: int) -> bool:
        only = self.own(row.avatar_id)[0]                            # N-469: a marked player may be of some accounts alone
        return bool(row.city_id and row.island_id and row.score >= minimum and not self.spared(row, game_account_id)
                    and (not only or game_account_id in only) and not self.rested(row.avatar_id)
                    and (self.towns.get(row.city_id) or {}).get("state") != "vacation" and self.spot(row)
                    and not (row.avatar_id in self.raided and self.raided[row.avatar_id] >= row.list_at)
                    and self.held.get(row.avatar_id, game_account_id) == game_account_id)

    def failures(self, avatar_id: str, game_account_id, chosen: dict):
        """(raids in a row that brought nothing, until when the player is left alone). One that brings points starts it over.
        A fight that another account lost says how strong the player is, not that this one would lose: see need()."""
        chosen = self.ruled(avatar_id, chosen)
        return failures([raid for raid in self.tried.get(avatar_id) or [] if raid.game_account_id == game_account_id
                         or raid.status == PiracyRaid.WON or raid.fought is False], chosen, self.now)

    def between(self, avatar_id: str, but=None, margin: float = 0) -> tuple[int, int]:
        """(more crew than this, less than this) for a player, 0 when not known: a raid lost says it had more than who went,
        one won that it had less. `but`: of that account only the fights it is known to have lost count;
        `margin`: how many times the crew of the defeat is asked for, at least. The crew of everybody starts over with the
        round and grows along it, so an old fight says more than it said then."""
        def today(raid):
            then, now = (max(1.0, (moment - self.start) / timedelta(days=1)) for moment in (raid.sent_at, self.now))
            return round(raid.crew * min(2.0, now / then))
        lost, won = [], None
        for raid in self.tried.get(avatar_id) or []:
            if raid.status == PiracyRaid.WON and raid.crew:
                won, lost = raid, [r for r in lost if r.crew < raid.crew]     # who had as much and lost was out of luck
            elif raid.status == PiracyRaid.LOST and raid.fought is not False:
                lost.append(raid)
                won = None if won and raid.crew >= won.crew else won
        return max((max(today(r), math.ceil(r.crew * margin)) for r in lost if r.game_account_id != but or r.fought), default=0), today(won) if won else 0

    def need(self, avatar_id: str, game_account_id) -> int:
        """The crew that this account has to pass: more than the most that another one lost with, or itself in a fight, and
        more still at each defeat in a row (N-483)."""
        count = 0
        for raid in self.tried.get(avatar_id) or []:
            if raid.status == PiracyRaid.WON:
                count = 0
            elif raid.status == PiracyRaid.LOST and raid.fought is not False and (raid.game_account_id != game_account_id or raid.fought):
                count += 1
        return self.between(avatar_id, but=game_account_id, margin=STRONGER[min(max(count, 1), len(STRONGER)) - 1])[0]

    def crew_of(self, avatar_id: str) -> int:
        """The least crew that the lists give away: the bonus of who holds points, and what was converted. A raid takes
        every point, so whoever fell and still kept half of them converted the rest."""
        seen = self.players.get(avatar_id) or []
        spent = sum(a.score - b.score for a, b in zip(seen, seen[1:]) if a.score * 0.5 <= b.score < a.score * FELL)
        return (BONUS_CREW if seen and seen[-1].score >= BONUS_POINTS else 0) + spent // FACTOR

    def guess(self, avatar_id: str) -> dict:
        """For the page: the crew the player should have, from the fights and from the lists."""
        more, less = self.between(avatar_id)
        more = max(more, self.crew_of(avatar_id))
        return {"more": more, "less": less if less > more else 0}

    def worth(self, avatar_id: str, game_account_id, chosen: dict) -> bool:
        if self.failures(avatar_id, game_account_id, chosen)[1]:
            return False
        if self.crew is None:
            return True
        need, (_more, less) = self.need(avatar_id, game_account_id), self.between(avatar_id)
        return (not need or self.crew > need) and (bool(less and self.crew >= less) or self.crew >= self.crew_of(avatar_id))

    def candidates(self, game_account_id, chosen: dict) -> list:
        """The lines of the last list that this account may go for, whatever the distance."""
        return [r for r in self.listed if self.trend(r) != "fell" and self.allowed(r, game_account_id, self.ruled(r.avatar_id, chosen)["hunt_min_points"])
                and self.worth(r.avatar_id, game_account_id, chosen)]

    def in_time(self, row, lands, chosen: dict) -> bool:
        """A player seen once only right after the list comes out; one that has been gathering, for longer."""
        # on the last day of the round the game renews the list every half hour: what counts is the reading
        since = row.read_at if self.last_day and row.list_at == self.list_at else row.list_at
        return lands - since <= timedelta(hours=chosen["hunt_steady_hours" if self.trend(row) == "steady" else "hunt_new_hours"])


def crew_soon(crew: int, can: int, chosen: dict) -> int:
    """The crew there will be for a raid: the points only become crew up to what the account asks for a raid."""
    return max(crew, min(crew + can, chosen["hunt_crew"]))


def fought(raid, seen: list) -> bool | None:
    """Of a raid that came back empty: True when the player still had the points in the next list (it was stronger), False
    when it had already spent them, None while no list tells. What the game itself said comes first (N-458)."""
    if raid.beaten is not None:
        return raid.beaten
    after = next((r for r in seen if r.list_at > raid.sent_at), None)
    return None if raid.status != PiracyRaid.LOST or after is None or not raid.points else after.score >= raid.points * FELL


def failures(raids: list, chosen: dict, now):
    count, until = 0, None
    for raid in raids:
        if until and raid.sent_at >= until:
            count, until = 0, None
        if raid.status == PiracyRaid.WON:
            count, until = 0, None
            continue
        count += 1
        if count >= chosen["hunt_tries"]:
            until = raid.sent_at + timedelta(days=chosen["hunt_rest_days"])
    return (0, None) if until and until <= now else (count, until)


def _newest_map(organization, server_id: str):
    from apps.worldintel.models import WorldDump

    return (WorldDump._base_manager.filter(account__organization=organization, game_account__server_id=server_id, status="complete")
            .order_by("-captured_at").first())


def fortress_towns(organization, server_id: str, newest) -> list[tuple]:
    """N-470: (player id, name, towns) of each marked player with a fortress in one of the last maps. A town that is no longer
    in the newest one, or where an account found no fortress after that, is left out. Maps read without a fortress show none."""
    from apps.worldintel.models import WorldDump, WorldDumpCity
    from apps.worldintel.services.marks import marks_of

    marks = list(marks_of(organization, server_id, "pirate_target"))
    if newest is None or not marks:
        return []
    maps = list(WorldDump._base_manager.filter(account__organization=organization, game_account__server_id=server_id, status="complete")
                .order_by("-captured_at")[:MAPS])
    when = {dump.pk: dump.captured_at for dump in maps}
    who = Q()
    for mark in marks:
        who |= Q(owner_id=mark.owner_id) if mark.owner_id else Q(owner_name__iexact=mark.owner_name)
    now, seen = {}, {}
    for town in WorldDumpCity._base_manager.filter(who, dump__in=maps).exclude(game_city_id="").values(
            "dump_id", "game_city_id", "name", "level", "ally_tag", "owner_id", "owner_name", "state", "actions_json",
            "island__island_id", "island__x", "island__y", "island__refreshed_at"):
        at = town["island__refreshed_at"] or when[town["dump_id"]]
        if town["dump_id"] == newest.pk:
            now[town["game_city_id"]] = town
        if isinstance(town["actions_json"], dict) and town["actions_json"].get("piracy_raid"):
            key = town["game_city_id"]
            seen[key] = max(seen.get(key, at), at)
    gone = {city: at for city, at in PiracyColony._base_manager.filter(
        game_account__account__organization=organization, game_account__server_id=server_id, gone_at__isnull=False,
        target_city_id__in=list(seen)).order_by("gone_at").values_list("target_city_id", "gone_at")} if seen else {}
    players: dict[str, tuple] = {}
    for key, at in sorted(seen.items(), key=lambda i: i[1], reverse=True):
        town = now.get(key)
        if town and town["owner_id"] and not (key in gone and gone[key] >= at):
            players.setdefault(town["owner_id"], (town["owner_id"], town["owner_name"], []))[2].append(
                {**town, "island_id": town["island__island_id"], "at": at})
    return list(players.values())


def one_way(distance: float) -> timedelta:
    return timedelta(minutes=max(SAME_ISLAND_MINUTES, ISLAND_MINUTES * distance))


def raids_from(field: Field, game_account, chosen: dict, bases: list[dict], at=None) -> list[dict]:
    """The raids that can leave from the bases at a moment (now), the one that brings the most for each hour of the ship
    first. bases: {"city", "level", "x", "y", "colony"}."""
    rows, found = field.candidates(game_account.pk, chosen), []
    rows += field.map_rows(game_account.pk, chosen, rows)
    for base in bases:
        colony, lost = base["colony"], None
        if colony is not None:
            # founded for someone: out of the list is not a fall (it may have gone up) — the raid goes anyway
            seen = field.players.get(colony.avatar_id) or []
            if seen and seen[-1].list_at < field.list_at and field.allowed(seen[-1], game_account.pk, 0) \
                    and field.worth(colony.avatar_id, game_account.pk, chosen):
                lost = seen[-1]
        for row in rows + ([lost] if lost else []):
            if field.crew is not None and not field.enough(row.avatar_id, chosen, field.crew):
                continue
            distance = math.dist(field.spot(row), (base["x"], base["y"]))
            lands = (at or field.now) + one_way(distance)
            back = lands + one_way(distance)                         # what it takes only counts when the ship is back
            its_own = colony is not None and row.avatar_id == colony.avatar_id
            unseen, on_map = getattr(row, "unseen", False), getattr(row, "seen_at", None)
            if distance > base["level"] or back >= field.ends or not (its_own or unseen or field.in_time(row, lands, chosen)):
                continue
            worth = row.score / ((2 * one_way(distance).total_seconds() + 600) / 3600)
            reason = "saiu de vista, colônia já perto" if row is lost else "fortaleza vista no mapa" if on_map else \
                "marcado por você" if field.picked(row) else \
                "vem juntando" if field.trend(row) == "steady" else "1ª vez na lista"
            found.append(((row is not lost, field.picked(row), not unseen, not on_map, worth), {"row": row, "distance": round(distance, 2), "base": base, "reason": reason}))
    return [item for _rank, item in sorted(found, key=lambda i: i[0], reverse=True)]


def pick_raid(field: Field, game_account, chosen: dict, bases: list[dict]) -> dict | None:
    """The best raid that no other account is about to send."""
    return next((item for item in raids_from(field, game_account, chosen, bases)
                 if field.aim(item["row"].avatar_id, game_account.pk)), None)


def sources(towns: list[dict], temporary, level: int) -> list[dict]:
    """N-468: the towns the settlers may leave from: those of the player (never one founded for a raid) that, by the last
    reading, have what a colony takes. With none, all of them: the agent looks at the real stock and says what lacks."""
    goods = COLONY_GOODS[min(level, max(COLONY_GOODS))]
    own = [{"city_id": str(c["id"]), "name": str(c.get("name") or ""), "x": _number(c["x"]), "y": _number(c["y"]),
            "has": all(_number(c.get(name)) >= amount for name, amount in goods.items())}
           for c in towns if c.get("id") and c.get("x") and c.get("y") and str(c["id"]) not in temporary]
    return [c for c in own if c["has"]] or own


def nearest(spot, towns: list[dict]) -> float:
    return min(math.dist(spot, (c["x"], c["y"])) for c in towns)


def open_islands(dump, spot, reach: int) -> tuple[dict, set]:
    """({pk: (island id, x, y)} of the islands that far from the place, the ones among them with room for a new town)."""
    from apps.worldintel.models import WorldDumpCity, WorldDumpIsland

    around = {pk: (island, x, y) for pk, island, x, y in WorldDumpIsland._base_manager.filter(
        dump=dump, x__gte=max(0, spot[0] - reach), x__lte=spot[0] + reach, y__gte=max(0, spot[1] - reach), y__lte=spot[1] + reach)
        .values_list("pk", "island_id", "x", "y") if math.dist((x, y), spot) <= reach}
    return around, set(WorldDumpCity._base_manager.filter(island_id__in=list(around), type__in=("empty", "buildplace"))
                       .exclude(position__in=(0, 17)).values_list("island_id", flat=True))


def suppliers(towns: list[dict], temporary, spot, goods: dict) -> list[dict]:
    """N-470: the towns that may send the next levels to a colony: by the last reading, those with all of it first, the
    nearest first."""
    own = [{"city_id": str(c["id"]), "name": str(c.get("name") or ""), "x": _number(c["x"]), "y": _number(c["y"]),
            "has": all(_number(c.get(name)) >= amount for name, amount in goods.items())}
           for c in towns if c.get("id") and c.get("x") and c.get("y") and str(c["id"]) not in temporary]
    return sorted(own, key=lambda c: (not c["has"], math.dist((c["x"], c["y"]), spot)))[:SUPPLIERS]


def climb_goods(level: int, wanted: int) -> dict:
    """What the levels after `level` take, above those that the settlers bring the goods for."""
    steps = [LEVEL_GOODS[n] for n in range(max(level, max(COLONY_GOODS)) + 1, wanted + 1) if n in LEVEL_GOODS]
    return {name: sum(step[name] for step in steps) for name in ("wood", "marble")}


def climb_time(wanted: int, hours: float) -> timedelta:
    """From the arrival of the settlers to a fortress of that level: a second trip with the goods, and the works."""
    works = sum(LEVEL_MINUTES[n] for n in range(max(COLONY_GOODS) + 1, wanted + 1))
    return timedelta(hours=hours, minutes=works + 15) if works else timedelta()


def rooms(field: Field, spot, top: int) -> list[tuple]:
    """[(level of fortress that reaches, distance, {"island_id", "x", "y"})] of the islands with room, the nearest first."""
    around, free = open_islands(field.dump, spot, top)
    found = []
    for pk in free:
        island_id, x, y = around[pk]
        gap = math.dist((x, y), spot)
        found.append((max(1, math.ceil(gap)), gap, {"island_id": island_id, "x": x, "y": y}))
    return sorted(found, key=lambda i: i[:2])


def pick_colony(field: Field, game_account, chosen: dict, home: tuple[int, int], home_level: int, towns: list[dict], but=(), crew: int | None = None,
                but_towns=()) -> dict | None:
    """Whom to found a colony for, and the islands to try: the closest to the target, its own first (the ship
    takes ten minutes for each island), then the ones with more targets around, then the ones nearest to a town it may leave
    from (`towns`). N-470: of a marked player, the town that asks for the lowest fortress, and the nearest one when two ask
    for the same; never one that looks made to raid and leave."""
    if field.dump is None or not field.ends or field.ends - field.now < ONE_MORE_RAID:
        return None
    usual = chosen["hunt_fortress_level"]
    listed, rows = field.candidates(game_account.pk, chosen), []
    for row in listed + field.map_rows(game_account.pk, chosen, listed):
        spot, picked = field.spot(row), field.picked(row)
        hours = nearest(spot, towns) * SHIP_MINUTES / 60
        late = field.now + timedelta(hours=hours) + ONE_MORE_RAID > field.ends
        if row.avatar_id in field.held or late or hours > field.ruled(row.avatar_id, chosen)["hunt_travel_hours"] \
                or (row.city_id in but_towns or field.mobile(row) if picked else row.avatar_id in but) \
                or (crew is not None and not field.enough(row.avatar_id, chosen, crew)) or (chosen["hunt_direct"] and math.dist(spot, home) <= home_level):
            continue
        # until the colony is ready a player seen once may well have converted
        rows.append((picked, row.score * (1 if field.trend(row) == "steady" else 0.5) / (6 + hours), row, spot, hours))
    rows.sort(key=lambda i: i[:2], reverse=True)
    done = set()
    for picked, _worth, row, spot, _hours in rows:
        if row.avatar_id in done or len(done) >= TRIED:
            continue
        done.add(row.avatar_id)
        ways = []
        for _picked, _value, item, place, hours in [i for i in rows if i[2].avatar_id == row.avatar_id] if picked else [(None, None, row, spot, 0)]:
            spots = []
            for level, gap, island in rooms(field, place, field.top(item, chosen)):
                if picked and field.now + timedelta(hours=hours) + climb_time(level, hours) + ONE_MORE_RAID > field.ends:
                    continue
                at = (island["x"], island["y"])
                others = sum(1 for other in rows if other[2].avatar_id != row.avatar_id and math.dist(other[3], at) <= usual)
                spots.append(((level if picked else 0, gap, -others, nearest(at, towns)), {**island, "level": max(level, usual)}))
            if spots:
                spots.sort(key=lambda s: s[0])
                ways.append((spots[0][0][0], hours, item.city_id, item, [s[1] for s in spots[:SPOTS]]))
        if ways and field.aim(row.avatar_id, game_account.pk):
            _level, _hours, _city, best, spots = min(ways, key=lambda w: w[:3])
            return {"row": best, "spots": spots}
    return None


def raze(colonies, orders: list[dict], away) -> list[dict]:
    """N-481: the points of the account can be taken through the fortress of any of its towns. A colony that is to be left
    loses its fortress at once, also while the game does not let it be abandoned yet."""
    leaving = {o["colony_id"] for o in orders if o["do"] == "abandon"}
    return [{"do": "raze", "level": c.level, **_place(c)} for c in colonies
            if str(c.pk) in leaving and c.town_id and c.level > 0 and not c.razed_at and _colony_out(away) != c.pk]


def raid_coming(game_account, event: dict) -> dict:
    """N-481: the words of the notice of a pirate raid on its way to the account: whom from, where to, when, and the
    points that it may take."""
    town = str(event.get("target_city_id") or "")
    colony = PiracyColony._base_manager.filter(game_account=game_account, status__in=PiracyColony.OPEN, town_id=town).first() if town else None
    who, where = str(event.get("origin_player") or "Alguém"), str(event.get("target_city") or "uma cidade")
    from apps.jobs.models import Job

    job = Job._base_manager.filter(game_account=game_account, action_code=17, status__in=("queued", "running", "scheduled")).order_by("-created_at").first()
    points = _number(job_inputs(job).get("last_capture_points")) if job else 0
    lines = [f"{who} vem assaltar {where}" + (f" [{colony.x}:{colony.y}], a colônia temporária" if colony else "")]
    if event.get("time_left_human"):
        lines.append(f"Chega em {event['time_left_human']}")
    if points:
        lines.append(f"A conta tem {points:,} pontos de captura".replace(",", "."))
    return {"title": "Assalto pirata na colônia temporária" if colony else f"Assalto pirata em {where}", "body": "\n".join(lines)}


# ── one step of the job ────────────────────────────────────────────────────────────────────────────────────────────

def _towns(game_account) -> list[dict]:
    from apps.game.models import AccountSnapshot

    snap = AccountSnapshot._base_manager.filter(game_account=game_account).only("cities").first()
    return [c for c in (snap.cities if snap else None) or [] if isinstance(c, dict)]


def _close(colony, status: str, message: str, now) -> None:
    colony.status, colony.message, colony.closed_at = status, message[:255], now
    colony.save(update_fields=["status", "message", "closed_at", "updated_at"])


def _leave(colony, why: str) -> dict:
    if colony.status != PiracyColony.LEAVING:
        colony.status, colony.message = PiracyColony.LEAVING, why[:255]
        colony.save(update_fields=["status", "message", "updated_at"])
    return {"do": "abandon", **_place(colony)}


def temporary_towns(game_account_id) -> set[str]:
    """The towns founded for a raid, also those already abandoned (the last reading may still have them). One that could
    not be abandoned stays as a town of the player."""
    return {town for _account, town in temporary_of([game_account_id])}


def temporary_of(game_account_ids) -> set[tuple[str, str]]:
    """(character, town) of the same towns, for several characters at once."""
    return {(str(account), str(town)) for account, town in PiracyColony._base_manager.filter(
        game_account_id__in=game_account_ids, status__in=(*PiracyColony.OPEN, PiracyColony.DONE))
        .exclude(town_id="").values_list("game_account_id", "town_id")}


def _place(colony) -> dict:
    return {"colony_id": str(colony.pk), "town_id": colony.town_id, "island_id": colony.island_id, "position": colony.position,
            "known_towns": colony.known_towns, "player_name": colony.player_name}


def loot_left(game_account, crew_total: int) -> int:
    """Points of what the raids brought that are still to become crew: crew_total is all the crew the job has made."""
    raid = PiracyRaid._base_manager.filter(game_account=game_account, status=PiracyRaid.WON).order_by("-sent_at").first()
    # the count of the job starts over with the round: nothing of the last one is left then
    if raid is None or not raid.to_convert or crew_total < raid.crew_total:
        return 0
    return max(0, raid.to_convert - (crew_total - raid.crew_total) * FACTOR)


def _colony_out(raid):
    """The colony that waits for the ship of this raid. A trip much longer than the way from there left from the town,
    whatever was asked for: the colony has nothing out."""
    if raid is None or raid.colony_id is None:
        return None
    if raid.lands_at and raid.lands_at - raid.sent_at > 2 * one_way(raid.distance) + timedelta(minutes=10):
        return None
    return raid.colony_id


def settle(game_account, points: int, ship_left: int, now, converting: int = 0, percent: int = 0, crew_total: int = 0,
           chosen: dict | None = None, told: dict | None = None) -> PiracyRaid | None:
    """The raid whose ship is still away (None when there is none). The points come in when it lands, so one that won is
    closed then, with what it brought (the points of a conversion leave only when it ends) and how much of it becomes crew;
    one without points when the ship is back, or as soon as the game tells how it ended (`told`, N-458)."""
    away = (PiracyRaid._base_manager.filter(Q(status=PiracyRaid.WON) | Q(status=PiracyRaid.LOST, beaten__isnull=False),
                                            game_account=game_account, back_at__gt=now).first() if ship_left > 0 else None)
    for raid in PiracyRaid._base_manager.filter(game_account=game_account, status=PiracyRaid.SENT):
        gained = points - raid.points_before + raid.converting - converting
        result = str(told.get("result") or "") if told and str(told.get("avatar_id") or "") == raid.avatar_id else ""
        if result == "won" and gained < LEAST:
            gained = _number(told.get("points"))
        if ship_left > 0 and (raid.back_at is None or raid.back_at > now - timedelta(minutes=5)):
            away = raid
            if not result and (raid.lands_at is None or raid.lands_at > now or gained < LEAST):
                continue
        raid.points_after, raid.gained = points, gained
        raid.status = PiracyRaid.WON if raid.gained >= LEAST else PiracyRaid.LOST
        if raid.status == PiracyRaid.WON:
            raid.to_convert = loot_left(game_account, crew_total) + raid.gained * percent // 100 // FACTOR * FACTOR
            raid.crew_total = crew_total
        elif result:
            raid.beaten = result == "lost"
        raid.save(update_fields=["points_after", "gained", "status", "to_convert", "crew_total", "beaten", "updated_at"])
        _tell_back(raid, chosen or options({}), now)
    return away


def _notify(game_account, title: str, body: str) -> None:
    """To the bell and the Telegram of the organization, once what was recorded is safe."""
    from apps.telegram.services.notifications import notify

    def send():
        try:
            notify("piracy_cycle", game_account=game_account, account=game_account.account, title=title, body=body)
        except Exception:  # noqa: BLE001 — a notice never stops the cycle
            logger.warning("Piracy cycle notice failed", exc_info=True)
    transaction.on_commit(send)


def _tell_back(raid, chosen: dict, now) -> None:
    if raid.status == PiracyRaid.WON:
        number = f"{raid.gained:,}".replace(",", ".")
        _notify(raid.game_account, f"Roubo de {raid.player_name}: +{number} pontos", "")
        return
    account = raid.game_account
    field = Field(account.account.organization, account.server_id, now, looking=True)
    count, until = field.failures(raid.avatar_id, account.pk, chosen)
    tries = field.ruled(raid.avatar_id, chosen)["hunt_tries"]
    title = {True: f"Perdeu para {raid.player_name}", False: f"{raid.player_name} estava sem pontos"}.get(
        raid.beaten, f"Roubo de {raid.player_name} não trouxe pontos")
    _notify(raid.game_account, title,
            f"Fica de fora até {timezone.localtime(until):%d/%m %H:%M}" if until else f"{count} de {tries} sem resultado")


def _climb_order(colony, field: Field | None, towns: list[dict]) -> dict:
    """N-470: what the agent needs to raise the fortress above what the settlers brought: where the goods may come from, what
    the levels take, until when they are of use, and the town to look at again before anything is spent."""
    if colony.wanted_level <= max(COLONY_GOODS) or field is None or field.ends is None:
        return {}
    until = parse_datetime(str((colony.supply or {}).get("arrives") or ""))
    return {"sources": suppliers(towns, temporary_towns(colony.game_account_id), (colony.x, colony.y), climb_goods(colony.level, colony.wanted_level)),
            "costs": {str(n): LEVEL_GOODS[n] for n in range(max(COLONY_GOODS) + 1, colony.wanted_level + 1)},
            "before": int((field.ends - ONE_MORE_RAID).timestamp()), "avatar_id": colony.avatar_id, "supply_until": int(until.timestamp()) if until else 0,
            "target_city_id": colony.target_city_id, "target_island_id": colony.target_island_id}


def name_orders(colonies, field: Field, orders: list[dict]) -> list[dict]:
    """N-472: the colonies for a marked player that do not have yet the name chosen for them."""
    leaving = {o["colony_id"] for o in orders if o["do"] == "abandon"}
    out = []
    for colony in colonies:
        name = field.own(colony.avatar_id)[1].get("town_name") if colony.status in (PiracyColony.BUILDING, PiracyColony.READY) else ""
        if name and name != colony.town_name and str(colony.pk) not in leaving:
            out.append({"do": "name", "name": name, **_place(colony)})
    return out


def colony_orders(colonies, away, over: bool, now, field: Field | None = None, towns: list[dict] = ()) -> list[dict]:
    """What each open colony needs: look whether it was founded, raise its fortress, or leave it."""
    orders = []
    for colony in colonies:
        if colony.status == PiracyColony.SAILING:
            if now > (colony.arrives_at or colony.created_at + timedelta(hours=24)) + COLONY_LOST:
                _close(colony, PiracyColony.FAILED, "a colônia não apareceu no jogo", now)
            elif colony.arrives_at is None or now >= colony.arrives_at:
                orders.append({"do": "look", **_place(colony)})
        elif _colony_out(away) == colony.pk:
            continue                                          # its raid is still out
        elif colony.status == PiracyColony.LEAVING or over:
            orders.append(_leave(colony, "a rodada acabou"))
        elif colony.status == PiracyColony.BUILDING and (colony.next_at is None or colony.next_at <= now):
            orders.append({"do": "fortress", "level": colony.wanted_level, **_place(colony), **_climb_order(colony, field, towns)})
    return orders


@transaction.atomic
def step(game_account, job, state: dict, now=None) -> dict:
    """What the job does now. `state` is what the agent has just read in the game: points, crew (with the bonus of the
    points held), converting (points on their way to crew), ship_left (s, the mission or the raid that is out: the
    account has one at a time), fortress_level, city_id, final_phase."""
    from apps.orgs.models import Organization

    now = now or timezone.now()
    organization = game_account.account.organization
    inputs = job_inputs(job)
    chosen, crew_total, final = options(inputs), _number(inputs.get("total_crew_converted")), bool(state.get("final_phase"))
    points, crew, converting = _number(state.get("points")), _number(state.get("crew")), _number(state.get("converting"))
    out = {"place": None, "hunt": chosen["hunt_enabled"], "orders": [], "raid": None, "convert": 0, "weak": False, "free_at": 0, "wake_at": 0}
    # in the final phase what becomes crew is the share chosen for it
    away = settle(game_account, points, _number(state.get("ship_left")), now, converting,
                  chosen["hunt_convert"] if chosen["hunt_enabled"] and not final else 0, crew_total, chosen,
                  state.get("raid") if isinstance(state.get("raid"), dict) else None)
    colonies = list(PiracyColony._base_manager.filter(game_account=game_account, status__in=PiracyColony.OPEN).order_by("created_at"))
    waiting = PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.WAITING).first()
    loans = list(PiracyColony._base_manager.filter(game_account=game_account, workers_at__isnull=False).order_by("created_at"))
    if not (chosen["place_control"] or chosen["hunt_enabled"] or colonies or waiting or loans):
        return out
    # one account decides at a time: two never go for the same player
    Organization._base_manager.select_for_update().filter(pk=organization.pk).values_list("pk", flat=True).first()
    field = Field(organization, game_account.server_id, now)
    kept = points - converting                                       # the converted ones only leave when it ends
    if chosen["place_control"] and not final:
        goal = goals(jobs_of(organization, game_account.server_id), field.listed).get(game_account.pk) or chosen["place_goal"] or GOALS[-1]
        want = wanted(field.steps, goal, field.list_at, field.ends) if field.list_at else None
        doing, surplus = place_step(kept, want)
        # N-442: what the raids brought and was not to be converted stays, also above the place
        out["convert"] = max(0, surplus - _saved(game_account, chosen, field.ends)) if chosen["hunt_enabled"] and surplus else surplus
        out["place"] = {"goal": goal, "want": want, "state": doing}
    if chosen["hunt_enabled"] and not final:
        out["convert"] = max(out["convert"], min(loot_left(game_account, crew_total), kept) // FACTOR * FACTOR)
    climbing = any(c.status == PiracyColony.BUILDING and c.wanted_level > max(COLONY_GOODS) for c in colonies)
    out["orders"] = colony_orders(colonies, away, field.ends is None, now, field, _towns(game_account) if climbing else ())
    if chosen["hunt_enabled"] and field.list_at:
        _hunt(out, game_account, chosen, state, field, colonies, away, final, kept, crew)
    elif not chosen["hunt_enabled"]:
        out["orders"] += [_leave(c, "ciclo especial desligado") for c in colonies if c.status in (PiracyColony.BUILDING, PiracyColony.READY)
                          and _colony_out(away) != c.pk]
        out["orders"] = [o for o in out["orders"] if o["do"] != "fortress"]
    razed = raze(colonies, out["orders"], away) if state.get("razes") and field.ends is not None else []
    if razed:
        out["raid"] = None                                           # what it brings would be taken through that fortress
    out["orders"] = razed + name_orders(colonies, field, out["orders"]) + out["orders"]
    moments = _wait(out, waiting, now) + _workers_back(out, loans, waiting, now) + _still_moving(out, game_account, now)
    if away and away.lands_at and away.lands_at > now:
        moments.append(away.lands_at + timedelta(minutes=1))         # what it brought is known then
    if away or converting:
        out["convert"] = 0                                           # what the raid brings is told by the points
    moments += [c.arrives_at if c.status == PiracyColony.SAILING else c.next_at for c in colonies if c.status in (PiracyColony.SAILING, PiracyColony.BUILDING)]
    out["wake_at"] = min((int(m.timestamp()) for m in moments if m and m > now), default=0)
    return out


def _still_moving(out: dict, game_account, now) -> list:
    """N-448: a town with something on its way to it or from it is not abandoned: its order waits for the arrival."""
    from apps.game.models import AccountSnapshot

    leaving = {o["town_id"] for o in out["orders"] if o["do"] == "abandon"}
    if not leaving:
        return []
    snap = AccountSnapshot._base_manager.filter(game_account=game_account).only("movements").first()
    until = {}
    for move in ((snap.movements if snap else None) or {}).get("movement_details") or []:
        if not isinstance(move, dict):
            continue
        ends = _number(move.get("event_time"))
        for side in ("origin", "target"):
            town = str((move.get(side) or {}).get("cityId") or "") if isinstance(move.get(side), dict) else ""
            if town in leaving and ends > now.timestamp():
                until[town] = max(until.get(town, 0), ends)
    out["orders"] = [o for o in out["orders"] if o["do"] != "abandon" or o["town_id"] not in until]
    return [datetime.fromtimestamp(ends, now.tzinfo) + timedelta(minutes=1) for ends in until.values()]


def _wait(out: dict, waiting, now) -> list:
    """N-443: a colony that waits for ships or citizens is only asked for again at its time; without a target it waits no more."""
    if waiting is None:
        return []
    found = next((o for o in out["orders"] if o["do"] == "found"), None)
    waiting.moved_at = now                                           # the ships stay kept while the job goes on asking
    if found is None:
        _close(waiting, PiracyColony.DONE, "sem alvo para a colônia", now)
        return []
    waiting.save(update_fields=["moved_at", "updated_at"])
    if not waiting.next_at or waiting.next_at <= now:
        return []
    out["orders"].remove(found)
    return [waiting.next_at]


def _workers_back(out: dict, loans, waiting, now) -> list:
    """The workers that went to complete the citizens of a colony go back to the gathering as the citizens grow back."""
    moments = []
    for colony in loans:
        if waiting is not None and colony.pk == waiting.pk and waiting.status == PiracyColony.WAITING and (waiting.next_at or now) <= now:
            continue                                                 # just taken, for the settlers about to leave
        since = parse_datetime(str(colony.workers.get("since") or ""))
        if not colony.workers.get("items") or not since or now - since > WORKERS_LOST:
            colony.workers_at = None
            colony.save(update_fields=["workers_at", "updated_at"])
        elif colony.workers_at <= now:
            out["orders"].append({"do": "workers", "colony_id": str(colony.pk), "city_id": colony.workers.get("city_id"),
                                  "items": colony.workers["items"]})
            moments.append(now + WORKERS_AGAIN)
        else:
            moments.append(colony.workers_at)
    return moments


def _saved(game_account, chosen: dict, ends) -> int:
    """What the raids of the round brought and the settings say to keep as points."""
    if chosen["hunt_convert"] >= 100 or not ends:
        return 0
    brought = PiracyRaid._base_manager.filter(game_account=game_account, status=PiracyRaid.WON, sent_at__gte=_round_start(ends))
    return sum(brought.values_list("gained", flat=True)) * (100 - chosen["hunt_convert"]) // 100


def _hunt(out: dict, game_account, chosen: dict, state: dict, field: Field, colonies, away, final: bool, kept: int, crew: int) -> None:
    now, field.crew = field.now, crew
    towns = _towns(game_account)
    home = next((c for c in towns if str(c.get("id") or "") == str(state.get("city_id") or "") and c.get("x") and c.get("y")), None)
    level = _number(state.get("fortress_level"))
    lacking = max(0, chosen["hunt_crew"] - crew)
    can = max(0, kept - BONUS_POINTS) // FACTOR                      # crew that the points above the bonus make
    out["weak"] = lacking > 0
    if lacking and can and not final:
        # what a raid asks for comes before the place, but never takes the points below the bonus
        out["convert"] = max(out["convert"], min(lacking, can) * FACTOR)
    ready = [c for c in colonies if c.status == PiracyColony.READY]
    base_of = {c.pk: {"city": c.town_id, "level": c.level, "x": c.x, "y": c.y, "colony": c} for c in ready}
    raiding = _colony_out(away)                                      # the colony whose raid is out, or about to leave
    if not away and not _number(state.get("ship_left")):
        bases = list(base_of.values())
        if chosen["hunt_direct"] and home and level:
            bases.append({"city": str(home["id"]), "level": level, "x": _number(home["x"]), "y": _number(home["y"]), "colony": None})
        found = pick_raid(field, game_account, chosen, bases)        # leaves out whoever asks for more crew than there is
        if found:
            row, base = found["row"], found["base"]
            out["raid"] = {"source_city_id": base["city"], "target_city_id": row.city_id, "target_island_id": row.island_id,
                           "avatar_id": row.avatar_id, "player_name": row.player_name, "points": row.score,
                           "list_at": row.list_at.isoformat(), "distance": found["distance"], "reason": found["reason"],
                           "check_mark": getattr(row, "seen_at", None) is not None,
                           "colony_id": str(base["colony"].pk) if base["colony"] else ""}
            raiding = base["colony"].pk if base["colony"] else None
    # N-448: with nobody left there for it the slot goes to the next one, also while the ship is out for another town
    free = now + timedelta(seconds=_number(state.get("ship_left")))
    for colony in list(ready):
        late = now >= (colony.ready_at or now) + COLONY_WAIT
        useless = (not lacking or late and not final) and not raids_from(field, game_account, chosen, [base_of[colony.pk]], at=free)
        if colony.pk != raiding and useless and not field.looking:   # a page only shows: nothing is decided by opening it
            out["orders"].append(_leave(colony, "esperou uma lista e não teve alvo" if late else "ninguém mais por perto"))
            ready.remove(colony)
    coming = field.list_at + timedelta(days=1) + LIST_READY
    # a raid counts as a mission: the town has none out when one is about to leave, from there or from a colony
    moments = [c.arrives_at + FORTRESS_TIME for c in colonies if c.status == PiracyColony.SAILING and c.arrives_at]
    moments += [c.next_at for c in colonies if c.status == PiracyColony.BUILDING and c.next_at]
    if (chosen["hunt_direct"] or ready) and coming < field.ends:
        moments.append(coming)
    out["free_at"] = min((int(m.timestamp()) for m in moments if m > now), default=0)
    live = [c for c in colonies if c.status in PiracyColony.OPEN]
    slots = chosen["hunt_colonies"] if chosen["hunt_colonies"] < ALL_SLOTS else 99
    # in the final phase nothing is converted: the crew there is has to be enough
    if not home or len(live) >= slots:
        return
    from .services import town_room
    # one just abandoned frees its slot at once, also before the towns of the account are read again
    gone = set(PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.DONE).exclude(town_id="").values_list("town_id", flat=True))
    towns = [c for c in towns if str(c.get("id")) not in gone]
    here = {str(c.get("id")) for c in towns}
    room = (town_room(towns) or 0) - sum(1 for c in live if not c.town_id or c.town_id not in here)
    failed = list(PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.FAILED, closed_at__gt=now - FOUND_AGAIN)
                  .values_list("avatar_id", "arrives_at", "target_city_id"))
    # N-443: what kept one from leaving for a player does not keep the others; settlers that left and failed do
    stopped = any(arrives_at for _avatar, arrives_at, _town in failed)
    leave = sources(towns, temporary_towns(game_account.pk), chosen["hunt_fortress_level"])
    found = pick_colony(field, game_account, chosen, (_number(home["x"]), _number(home["y"])), level, leave,
                        but={avatar for avatar, _arrives, _town in failed}, but_towns={town for _avatar, _arrives, town in failed}, crew=crew_soon(crew, 0 if final else can, chosen)) if room > 0 and not stopped and leave else None
    if found:
        row = found["row"]
        first = found["spots"][0]
        leave.sort(key=lambda c: math.dist((c["x"], c["y"]), (first["x"], first["y"])))
        out["orders"].append({"do": "found", "avatar_id": row.avatar_id, "player_name": row.player_name, "points": row.score,
                              "target_city_id": row.city_id, "target_island_id": row.island_id, "spots": found["spots"], "sources": leave[:SOURCES],
                              "check_mark": field.picked(row), "travel_hours": field.ruled(row.avatar_id, chosen)["hunt_travel_hours"], "before": int((field.ends - ONE_MORE_RAID).timestamp())})


# ── what the agent did ─────────────────────────────────────────────────────────────────────────────────────────────

def _when(value, now):
    seconds = _number(value)
    return now + timedelta(seconds=seconds) if seconds else None


def _rename_read(game_account, town_id: str, name: str) -> None:
    """The name also in the last reading, so that the pages show it before the next one."""
    from apps.game.models import AccountSnapshot

    with transaction.atomic():
        snap = AccountSnapshot._base_manager.select_for_update().filter(game_account=game_account).only("cities").first()
        towns = [c for c in (snap.cities if snap else None) or [] if isinstance(c, dict) and str(c.get("id")) == town_id]
        for town in towns:
            town["name"] = name
        if towns:
            snap.save(update_fields=["cities"])


def _text(data: dict, key: str, size: int = 32) -> str:
    return str(data.get(key) or "")[:size]


def _colony(game_account, pk):
    try:
        return PiracyColony._base_manager.filter(pk=pk, game_account=game_account).first() if pk else None
    except (ValidationError, ValueError):
        return None


def _ships_back(game_account, now):
    """When the next merchant ships of the account are home or unloaded, as its last reading shows."""
    from apps.game.models import AccountSnapshot

    snap = AccountSnapshot._base_manager.filter(game_account=game_account).only("movements").first()
    times = []
    for move in ((snap.movements if snap else None) or {}).get("movement_details") or []:
        if isinstance(move, dict) and move.get("is_own") is True and move.get("mission") in ("transport", "plunder"):
            try:
                times.append(float(move.get("event_time") or 0))
            except (TypeError, ValueError):
                continue
    return min((datetime.fromtimestamp(t, now.tzinfo) + timedelta(minutes=1) for t in times if t > now.timestamp()), default=None)


def _not_founded(game_account, data: dict, now) -> dict:
    """N-443: what is wrong with the player only puts that player aside; ships and citizens are waited for, the ships kept."""
    scope, message, ships = _text(data, "scope"), _text(data, "message", 255), _number(data.get("ships"))
    told = {"avatar_id": _text(data, "avatar_id"), "player_name": _text(data, "player_name", 128), "target_city_id": _text(data, "target_city_id"),
            "target_island_id": _text(data, "target_island_id"), "points": _number(data.get("points")), "island_id": _text(data, "island_id"),
            "position": _number(data.get("position")), "x": _number(data.get("x")), "y": _number(data.get("y")), "message": message}
    if scope == "target":
        colony = PiracyColony._base_manager.create(game_account=game_account, status=PiracyColony.FAILED, closed_at=now,
                                                   gone_at=now if data.get("gone") else None, **told)
        return {"ok": True, "colony_id": str(colony.pk)}
    again = now + (WAIT_AGAIN if scope == "wait" else FOUND_AGAIN)
    if ships:
        again = max(now + timedelta(minutes=5), min(again, _ships_back(game_account, now) or again))
    colony = PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.WAITING).first() or PiracyColony(
        game_account=game_account, status=PiracyColony.WAITING)
    for key, value in {**told, "ships": min(ships, 1000), "next_at": again, "moved_at": now}.items():
        setattr(colony, key, value)
    colony.save()
    return {"ok": True, "colony_id": str(colony.pk)}


def _fortress_at(game_account, data: dict, now) -> dict:
    """The fortress was demolished in the city of the job: the account is told where the piracy goes on, or that it waits."""
    town, ready = _text(data, "city_id"), _when(data.get("seconds"), now)
    if not town:
        _notify(game_account, "Pirataria parada: conta sem fortaleza", "Volta sozinha quando houver uma fortaleza dos piratas")
        return {"ok": True}
    name = next((str(c.get("name") or "") for c in _towns(game_account) if str(c.get("id")) == town), "")
    _notify(game_account, f"Fortaleza agora em {name}" if name else "A fortaleza mudou de cidade",
            f"A pirataria segue por lá, pronta {timezone.localtime(ready):%d/%m às %H:%M}" if ready else f"A pirataria segue por lá, no nível {_number(data.get('level'))}")
    return {"ok": True}


def _borrowed(game_account, data: dict, now) -> dict:
    """The workers about to leave the gathering of a city; those still to be put back there from before join them."""
    city_id, taken = _text(data, "city_id"), {}
    waiting = PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.WAITING).first() or PiracyColony(
        game_account=game_account, status=PiracyColony.WAITING)
    others = [c for c in PiracyColony._base_manager.filter(game_account=game_account, workers_at__isnull=False) if c.workers.get("city_id") == city_id]
    for item in [i for c in others for i in c.workers.get("items") or []] + [i for i in data.get("items") or [] if isinstance(i, dict)]:
        resource, before, count = str(item.get("resource") or ""), _number(item.get("before")), _number(item.get("taken"))
        if resource in ("resource", "tradegood") and count > 0:
            had = taken.setdefault(resource, {"resource": resource, "before": 0, "taken": 0})
            had["before"], had["taken"] = max(had["before"], before), had["taken"] + count
    if not city_id or not taken:
        return {"ok": False, "error": "nothing borrowed"}
    if waiting.workers.get("items") and waiting.workers.get("city_id") != city_id:
        return {"ok": False, "error": "another town is still to get its workers back"}      # N-468: one town at a time
    for colony in others:
        if colony.pk != waiting.pk:
            colony.workers, colony.workers_at = {}, None
            colony.save(update_fields=["workers", "workers_at", "updated_at"])
    waiting.workers = {"city_id": city_id, "since": now.isoformat(), "items": list(taken.values())}
    waiting.workers_at, waiting.next_at, waiting.moved_at = now, now, now
    waiting.save()
    return {"ok": True, "colony_id": str(waiting.pk)}


def prize_mission(game_account, data: dict, now) -> dict:
    """N-476: what the missions of the round give, one by one: the page says whether the piracy of the round was worth it."""
    ends = (PiracyRank._base_manager.filter(organization=game_account.account.organization, server_id=game_account.server_id, round_ends__gt=now)
            .order_by("-list_at").values_list("round_ends", flat=True).first())
    if not ends:
        return {"ok": False, "error": "no round"}
    with transaction.atomic():
        row, _ = PiracyPrize._base_manager.select_for_update().get_or_create(game_account=game_account, round_ends=ends)
        row.missions = {"count": _number(row.missions.get("count")) + 1, "gold": _number(row.missions.get("gold")) + _number(data.get("gold")),
                        "points": _number(row.missions.get("points")) + _number(data.get("points"))}
        row.save(update_fields=["missions", "updated_at"])
    return {"ok": True}


def report(game_account, data: dict, now=None) -> dict:
    """The agent says what it did: borrow, founding or not_founded, workers, founded, fortress, raid, razed, mission, gone
    or failed."""
    now = now or timezone.now()
    what, message = str(data.get("what") or ""), why(data.get("message"))      # N-468: in words, it goes to notices and pages
    data = {**data, "message": message}
    if what == "not_founded":
        return _not_founded(game_account, data, now)
    if what == "mission":
        return prize_mission(game_account, data, now)
    if what == "fortress_lost":                                      # N-467: where to look for it
        towns = [c for c in _towns(game_account) if any(isinstance(b, dict) and b.get("building") == "pirateFortress" for b in c.get("buildings") or [])]
        return {"ok": True, "temporary": sorted(temporary_towns(game_account.pk)), "likely": [str(c.get("id")) for c in towns]}
    if what == "fortress_at":
        return _fortress_at(game_account, data, now)
    if what == "borrow":
        return _borrowed(game_account, data, now)
    if what == "founding":
        # said before the settlers leave: whatever happens next, the towns the account had are never abandoned
        colony = PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.WAITING).first() or PiracyColony(game_account=game_account)
        for key, value in {
                "status": PiracyColony.SAILING, "avatar_id": _text(data, "avatar_id"), "player_name": _text(data, "player_name", 128),
                "target_city_id": _text(data, "target_city_id"), "target_island_id": _text(data, "target_island_id"),
                "points": _number(data.get("points")), "island_id": _text(data, "island_id"), "position": _number(data.get("position")),
                "x": _number(data.get("x")), "y": _number(data.get("y")), "wanted_level": max(1, _number(data.get("level"))),
                "known_towns": [str(t) for t in data.get("known_towns") or []], "arrives_at": _when(data.get("seconds"), now),
                "message": message, "ships": 0, "next_at": None, "moved_at": now}.items():
            setattr(colony, key, value)
        colony.workers_at = now + WORKERS_AGAIN if colony.workers_at else None
        colony.save()
        return {"ok": True, "colony_id": str(colony.pk)}
    colony = _colony(game_account, data.get("colony_id"))
    if what == "workers" and colony is not None:
        items = [i for i in data.get("items") or [] if isinstance(i, dict) and _number(i.get("taken")) > 0]
        colony.workers = {**colony.workers, "items": items} if items else {}
        colony.workers_at = now + WORKERS_AGAIN if items else None
        colony.save(update_fields=["workers", "workers_at", "updated_at"])
        return {"ok": True, "left": sum(_number(i["taken"]) for i in items)}
    if what == "raid":
        round_trip, sent = _number(data.get("seconds")), bool(data.get("sent"))
        if not data.get("legs"):
            round_trip *= 2                                          # an agent before 0.20.2 tells only the way there
        code = data.get("code")
        raid = PiracyRaid._base_manager.create(
            game_account=game_account, colony=colony, status=PiracyRaid.SENT if sent else PiracyRaid.REFUSED,
            avatar_id=_text(data, "avatar_id"), player_name=_text(data, "player_name", 128), city_id=_text(data, "target_city_id"),
            island_id=_text(data, "target_island_id"), points=_number(data.get("points")), list_at=parse_datetime(_text(data, "list_at", 40)),
            distance=float(data.get("distance") or 0), reason=_text(data, "reason", 120), crew=_number(data.get("crew")),
            points_before=_number(data.get("points_before")), converting=_number(data.get("converting")),
            code=code if isinstance(code, int) else None, sent_at=now, lands_at=_when(round_trip // 2, now) if sent else None,
            back_at=_when(round_trip, now) if sent else None, message=message)
        return {"ok": True, "raid_id": str(raid.pk)}
    if colony is None or colony.status not in PiracyColony.OPEN:
        return {"ok": False, "error": "colony not found"}
    if what == "founded":
        town = _text(data, "town_id")
        if not town or town in colony.known_towns:
            return {"ok": False, "error": "that town is not new"}
        colony.town_id, colony.status, colony.next_at, colony.moved_at = town, PiracyColony.BUILDING, None, now
        _notify(game_account, f"Colônia fundada perto de {colony.player_name}", f"[{colony.x}:{colony.y}]")
    elif what == "named":
        name = town_name(data.get("name"))
        colony.town_name = name                                      # also when the game refused it: it is not asked for again
        if data.get("done"):
            _rename_read(game_account, colony.town_id, name)
    elif what == "fortress":
        level, wait = _number(data.get("level")), _when(data.get("seconds"), now)
        waiting, ships, sent = bool(data.get("waiting")), _number(data.get("ships")), data.get("supply")
        if level > colony.level or (wait and not waiting):
            colony.moved_at = now
        stuck = (waiting or not wait) and now - (colony.moved_at or colony.created_at) > (SUPPLY_LOST if waiting else STUCK)
        stuck = stuck or bool(data.get("give_up"))                   # N-470: no use going on: it stays at the level it has
        if ships:
            wait = max(now + timedelta(minutes=5), min(wait or now + WAIT_AGAIN, _ships_back(game_account, now) or now + WAIT_AGAIN))
        if isinstance(sent, dict) and _when(sent.get("seconds"), now):
            colony.supply = {"wood": _number(sent.get("wood")), "marble": _number(sent.get("marble")), "arrives": _when(sent["seconds"], now).isoformat()}
        colony.ships = min(ships, 1000)
        colony.gone_at = now if data.get("gone") else colony.gone_at
        colony.level, colony.message = level, message
        colony.next_at = wait or now + LOOK_AGAIN
        if (level >= colony.wanted_level and not wait) or (stuck and level):
            colony.status, colony.ready_at, colony.next_at = PiracyColony.READY, now, None
        elif stuck:
            colony.status, colony.message = PiracyColony.LEAVING, ("a fortaleza não subiu: " + message)[:255]
    elif what == "razed":
        colony.razed_at = now if not _number(data.get("level")) else None
    elif what in ("gone", "failed"):
        colony.workers_at = now if colony.workers_at and what == "failed" else colony.workers_at
        _close(colony, PiracyColony.DONE if what == "gone" else PiracyColony.FAILED, message or colony.message, now)
        _notify(game_account, f"Colônia de {colony.player_name} " + ("abandonada" if what == "gone" else "falhou"), colony.message)
        return {"ok": True, "status": colony.status}
    else:
        return {"ok": False, "error": "unknown"}
    colony.save()
    return {"ok": True, "status": colony.status}


# ── what the pages show ────────────────────────────────────────────────────────────────────────────────────────────

LOG_SIZE = 12


def _log(accounts, now, dump=None, since=None) -> dict:
    """The colonies still open and the last raids (those of the round, from `since`), with where each one went."""
    from apps.worldintel.models import WorldDumpIsland
    from apps.worldintel.services.changes import map_url

    colonies = list(PiracyColony._base_manager.filter(game_account__in=accounts).select_related("game_account")
                    .filter(status__in=PiracyColony.OPEN).order_by("created_at"))
    every = PiracyRaid._base_manager.filter(game_account__in=accounts).select_related("game_account", "colony").order_by("-sent_at")
    if since:
        every = every.filter(sent_at__gte=since)
    raids = list(every)
    spots = {i: (x, y) for i, x, y in WorldDumpIsland._base_manager.filter(
        dump=dump, island_id__in={r.island_id for r in raids}).values_list("island_id", "x", "y")} if dump and raids else {}
    for item in colonies + raids:
        spot = (item.x, item.y) if isinstance(item, PiracyColony) else spots.get(item.island_id)
        item.spot = "%s:%s" % spot if spot else ""
        item.map = map_url(item.spot, item.game_account.server_id) if spot else ""
    for colony in colonies:
        moment = colony.arrives_at if colony.status == PiracyColony.SAILING else colony.next_at
        colony.left = max(0, int((moment - now).total_seconds())) if moment else 0
    seen: dict[str, list] = {}
    for row in PiracyRank._base_manager.filter(organization=accounts[0].account.organization, server_id=accounts[0].server_id, list_at__gt=min(r.sent_at for r in raids),
                                               avatar_id__in={r.avatar_id for r in raids if r.status == PiracyRaid.LOST}).order_by("list_at") if raids else []:
        seen.setdefault(row.avatar_id, []).append(row)
    for raid in raids:
        raid.fought = fought(raid, seen.get(raid.avatar_id) or [])
        raid.left = max(0, int((raid.back_at - now).total_seconds())) if raid.status == PiracyRaid.SENT and raid.back_at else 0
    back = [r for r in raids if r.status in (PiracyRaid.WON, PiracyRaid.LOST)]
    loans = [{"name": c.game_account.name, "count": sum(_number(i.get("taken")) for i in c.workers.get("items") or [])}
             for c in PiracyColony._base_manager.filter(game_account__in=accounts, workers_at__isnull=False).select_related("game_account")]
    return {"loans": [i for i in loans if i["count"]], "colonies": colonies, "raids": raids[:LOG_SIZE], "more": raids[LOG_SIZE:], "count": len(raids),
            "won": sum(1 for r in back if r.status == PiracyRaid.WON), "back": len(back), "gained": sum(max(0, r.gained or 0) for r in back)}


def _round_start(ends):
    return ends - timedelta(days=ROUND_DAYS) if ends else None


def _place_view(goal: int | None, steps: dict, list_at, ends, points: int) -> dict | None:
    if not goal:
        return None
    want = wanted(steps, goal, list_at, ends) if list_at else None
    state = place_step(points, want)[0]
    return {"goal": goal, "points": points, "want": want, "state": state, "missing": max(0, (want or 0) - points) if state == "climb" else 0,
            "over": points - want if want and state == "above" else 0,
            "pct": min(100, round(100 * points / want)) if want else 0, "from": max(1, goal - WINDOW_UP), "to": goal + WINDOW_DOWN}


def resting(game_account, chosen: dict, crew: int, now) -> list[dict]:
    """The players that did not give in to this account: how many raids in a row brought nothing and until when they are
    left alone, or the crew that it still lacks."""
    field, out = Field(game_account.account.organization, game_account.server_id, now, looking=True), []
    for avatar_id, raids in field.tried.items():
        (count, until), need = field.failures(avatar_id, game_account.pk, chosen), field.need(avatar_id, game_account.pk)
        need = need if crew <= need else 0
        if count or need:
            out.append({"name": raids[-1].player_name, "count": count, "tries": field.ruled(avatar_id, chosen)["hunt_tries"], "until": until, "need": need})
    return sorted(out, key=lambda i: (i["until"] is None, not i["need"], -i["count"], i["name"].casefold()))


def upcoming(game_account, inputs: dict, now) -> dict:
    """What the cycle does next for this account, and what it is waiting for: the very decision of the job, for the page."""
    field = Field(game_account.account.organization, game_account.server_id, now, looking=True)
    if not field.list_at:
        return {"why": "esperando a primeira lista da rodada"}
    chosen, crew, points = options(inputs), _number(inputs.get("last_complete_crew_points")), _number(inputs.get("last_capture_points"))
    colonies = list(PiracyColony._base_manager.filter(game_account=game_account, status__in=PiracyColony.OPEN).order_by("created_at"))
    away = PiracyRaid._base_manager.filter(game_account=game_account, status__in=(PiracyRaid.SENT, PiracyRaid.WON), back_at__gt=now).first()
    until = _number(inputs.get("last_state_updated_at")) + _number(inputs.get("last_time_remaining"))
    free = max(now, datetime.fromtimestamp(until, now.tzinfo)) if until else now
    free = max(free, away.back_at) if away else free
    state = {"city_id": inputs.get("city_id"), "fortress_level": inputs.get("last_fortress_level")}

    def decided(moment):
        field.now = moment
        out = {"orders": [], "raid": None, "convert": 0, "free_at": 0}
        _hunt(out, game_account, chosen, state, field, colonies, None, bool(inputs.get("piracy_final_phase_active")), points, crew)
        return out

    raid = decided(free)["raid"] if free < field.ends else None
    out = decided(now)
    found = next((o for o in out["orders"] if o["do"] == "found"), None)
    if raid:
        raid = {**raid, "at": free, "waits": free > now, "crew": field.guess(raid["avatar_id"]), "mine": crew}
    if found:
        spot = found["spots"][0]
        distance = nearest((spot["x"], spot["y"]), found["sources"])
        found = {**found, "at": free, "waits": free > now, "distance": round(distance), "hours": round(distance * SHIP_MINUTES / 60, 1)}
        waiting = PiracyColony._base_manager.filter(game_account=game_account, status=PiracyColony.WAITING, next_at__gt=now).first()
        if waiting:
            found.update(waiting=waiting.message, kept=waiting.ships, at=waiting.next_at, waits=True)
    why = ""
    if not raid and not found and not colonies and not away:
        targets = len(field.candidates(game_account.pk, chosen))
        why = (f"faltam {chosen['hunt_crew'] - crew} de tripulação" if crew < chosen["hunt_crew"] else
               "ninguém da lista serve de alvo" if not targets else
               f"{targets} na lista, nenhum ao alcance a tempo" + (" nem vaga para colônia" if chosen["hunt_colonies"] else ""))
    return {"raid": raid, "found": found, "why": why}


def account_view(game_account, inputs: dict, now=None) -> dict:
    """For the page of the piracy job: its settings, the place it keeps, its colonies and its raids of the round."""
    now = now or timezone.now()
    organization, server_id = game_account.account.organization, game_account.server_id
    chosen = options(inputs)
    listed = list(PiracyRank._base_manager.filter(organization=organization, server_id=server_id, round_ends__gt=now).order_by("-list_at")[:200])
    listed = [r for r in listed if r.list_at == listed[0].list_at]
    ends, list_at = (listed[0].round_ends, listed[0].list_at) if listed else (None, None)
    place = None
    if chosen["place_control"]:
        goal = goals(jobs_of(organization, server_id), listed).get(game_account.pk) or chosen["place_goal"]
        place = _place_view(goal, {r.place: r.score for r in listed}, list_at, ends, _number(inputs.get("last_capture_points")))
    log = _log([game_account], now, _newest_map(organization, server_id), _round_start(ends))
    running = jobs_of(organization, server_id).get(game_account.pk) if chosen["hunt_enabled"] else None
    # the page may be of a job that already ended: what counts is what the one in the queue knows
    log["resting"] = resting(game_account, chosen, _number(inputs.get("last_complete_crew_points")), now) if log["raids"] or chosen["hunt_enabled"] else []
    return {"options": chosen, "place": place, "next": upcoming(game_account, running[1], now) if running else None, **log, "show": bool(chosen["hunt_enabled"] or log["colonies"] or log["raids"])}


def panel(organization, server_id: str, board: dict, dump=None, now=None) -> dict:
    """For the ranking page: the place each account keeps, what the 50 first will show once all are there, and the cycle."""
    now = now or timezone.now()
    jobs = jobs_of(organization, server_id)
    current = bool(board) and board["ends"] > now
    listed = list(PiracyRank._base_manager.filter(organization=organization, server_id=server_id, list_at=board["lists"][-1])) if current else []
    steps = {r.place: r.score for r in listed}
    places = {}
    for ga_id, goal in goals(jobs, listed).items():
        ga, inputs = jobs[ga_id]
        view = _place_view(goal, steps, listed[0].list_at if listed else None, board["ends"] if current else None, _number(inputs.get("last_capture_points")))
        places[ga.name.casefold()] = {**view, "name": ga.name}
    for item in (board or {}).get("mine", []) + (board or {}).get("absent", []):
        item["goal"] = places.get(item["name"].casefold())
    top = (board or {}).get("top") or 50
    cover = [next((p["name"] for p in places.values() if p["from"] <= n <= p["to"]), "") for n in range(1, top + 1)]
    hunting = [ga.name for ga, inputs in jobs.values() if options(inputs)["hunt_enabled"]]
    start = _round_start(board["ends"]) if board else None
    log = _log(_accounts(organization, server_id), now, dump, start)
    return {"places": places, "cover": [{"n": n + 1, "name": name} for n, name in enumerate(cover)], "covered": sum(1 for c in cover if c),
            "hunting": hunting, **log, "show": bool(hunting or log["colonies"] or log["raids"])}


def _accounts(organization, server_id: str) -> list:
    from apps.accounts.models import GameAccount

    return list(GameAccount._base_manager.filter(account__organization=organization, server_id=server_id))
