"""N-434: one decision per character on when to use Poseidon (and Hermes), and what it saved.

The bonus only counts for the ships that leave while it is on (4 h), so the agent asks here right before each departure.
The hub sees everything of the character: what is ready to leave now and the next legs of its raids. Poseidon goes when
the ships about to leave together make a large shipment (the organization's own rule) or a raid leaves for long, unless
the raid's next legs would get more out of it. Nothing waits for a miracle.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta

from django.db.models import Sum
from django.utils import timezone

POSEIDON, HERMES = "Templo de Poseidon", "Templo de Hermes"
WINDOW = 4 * 3600
AHEAD = 6 * 3600              # how far the raid's legs are predictable enough to be compared
TOGETHER = 20 * 60            # what leaves within this time leaves together
LONG_LEG = 30 * 60            # a shorter raid leg is not worth a miracle by itself
RAID_WEIGHT, FREIGHTER_WEIGHT = 30, 20     # in merchant ships
SHORTEST = 600                # the shortest transport of the game
LOADING = 35 * 60             # the usual time a raid takes to load
ARRIVAL_CHECK = 120           # the agent looks at the battle this long after the arrival
KEEP_DAYS = 35
PERIODS = (("24h", "24h", 1), ("7d", "7d", 7), ("30d", "30d", 30))
ACTIVE_JOBS = ("queued", "running", "scheduled")


def _inputs(raw) -> dict:
    for _ in range(2):                         # some are stored encoded twice
        if isinstance(raw, str):
            try:
                raw = json.loads(raw or "{}")
            except ValueError:
                return {}
    return raw if isinstance(raw, dict) else {}


def _int(value, default=0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _duration(text) -> int:
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u.lower()] for n, u in re.findall(r"(\d+)\s*([dhms])", str(text or ""), re.I))


def human(seconds) -> str:
    minutes = round(max(0, int(seconds or 0)) / 60)
    return f"{minutes // 60}h {minutes % 60:02d}min" if minutes >= 60 else f"{minutes}min"


# ── the temples ──────────────────────────────────────────────────────────────

def temple_state(cities, name=POSEIDON, now=None, last_until=None) -> dict:
    """{"state": active | regen | ready | none, "until", "ready_at" (epochs), "effect", "city_id"} from the last
    reading of the character's temples, moved on to now. last_until: the end of the last bonus the hub recorded."""
    moment = int((now or timezone.now()).timestamp())
    temples = []
    for city in cities if isinstance(cities, list) else []:
        state = city.get("miracle_state") if isinstance(city, dict) else None
        if not isinstance(state, dict) or str(state.get("wonder_name") or "").split(" (")[0].strip() != name:
            continue
        try:
            read = int(datetime.fromisoformat(str(state.get("updated_at"))).timestamp())
        except (TypeError, ValueError):
            read = 0
        temples.append((read, str(city.get("id") or ""), state))
    if not temples:
        return {"state": "none", "until": 0, "ready_at": 0, "effect": 0.0, "city_id": ""}
    temples.sort(key=lambda t: t[0], reverse=True)
    match = re.search(r"(\d+)\s*%", str(temples[0][2].get("wonder_effect") or ""))
    out = {"state": "ready", "until": 0, "ready_at": 0, "effect": int(match[1]) / 100 if match else 1.0,
           "city_id": temples[0][1]}
    wait = 86400 // len(temples)               # the more of its cities have the temple, the sooner it is ready
    for read, city_id, state in temples:
        if "ativado por" in str(state.get("duration_text") or "").lower() and read:
            until = read + min(WINDOW, _duration(state.get("duration_text")) or WINDOW)
            if last_until and last_until > read:
                until = min(until, last_until)
            if until > out["until"]:
                out.update(until=until, ready_at=max(out["ready_at"], until - WINDOW + wait))
    newest = temples[0][0]
    for read, city_id, state in temples:
        text = str(state.get("cooldown_text") or "").lower()
        if "tempo restante" in text and read and newest - read < 86400 and read + 60 >= (out["until"] - WINDOW if out["until"] else 0):
            out["ready_at"] = max(out["ready_at"], read + _duration(text.partition("tempo restante")[2]))
    if out["until"] > moment:
        out["state"] = "active"
    elif out["ready_at"] > moment:
        out["state"] = "regen"
    else:
        enabled = next((c for _r, c, s in temples if str(s.get("activate_state") or "").lower() == "enabled"), "")
        out["city_id"] = enabled or out["city_id"]
    return out


# ── what is going to leave ───────────────────────────────────────────────────

def raid_legs(jobs, now=None, names=None) -> list[dict]:
    """The next sea legs of the character's raids, from where each job is. jobs: (inputs, scheduled_for) pairs."""
    moment = int((now or timezone.now()).timestamp())
    names, legs = names or {}, []
    for raw, scheduled in jobs:
        d = _inputs(raw)
        phase = str(d.get("_phase") or "send")
        if d.get("_advance_raid") or d.get("_land_route") or (phase == "send" and (d.get("raid_paused") or d.get("raid_skip"))):
            continue
        at = max(moment, int(scheduled.timestamp())) if scheduled else moment
        trip = _int(d.get("_normal_travel")) or _int(d.get("_travel_seconds"))
        if trip <= 0:
            continue
        home, target = str(d.get("_loot_origin") or d.get("source_city_id") or ""), str(d.get("target_city_id") or "")
        origin, enemy = names.get(home) or "Cidade", names.get(target) or str(d.get("target_name") or "Alvo")

        def leg(kind, when):
            back = kind == "raid_back"
            legs.append({"kind": kind, "at": int(when), "seconds": trip, "origin": enemy if back else origin,
                         "target": origin if back else enemy})

        more = str(d.get("multi_trip", "true")).lower() not in ("false", "0", "no") and not d.get("_finish_target") \
            and _int(d.get("_trips_done")) < (_int(d.get("max_trips")) or 1)
        if phase == "wait_movements" and not d.get("_loading"):
            landed = max(moment, _int(d.get("_return_eta")) or at)
        else:
            if phase == "send" or phase == "wait_blockade":
                leg("raid_out", at)
                loaded = at + trip + LOADING
            elif phase == "wait_movements":
                loaded = max(moment, _int(d.get("_return_eta")) or at)
            elif phase == "check_battle":
                loaded = max(moment, at - ARRIVAL_CHECK) + LOADING
            else:
                continue
            leg("raid_back", loaded)
            landed = loaded + trip
        queue = d.get("raid_queue") if isinstance(d.get("raid_queue"), list) else []
        if more:
            leg("raid_out", landed + 120)
        elif queue and isinstance(queue[0], dict) and _int(queue[0].get("trip")):
            nxt = queue[0]
            legs.append({"kind": "raid_out", "at": landed + 180, "seconds": _int(nxt["trip"]),
                         "origin": str(nxt.get("origin") or origin), "target": str(nxt.get("name") or "Alvo")})
    return sorted(legs, key=lambda x: x["at"])


def shipments(jobs, cities, now=None, horizon=TOGETHER, exclude="") -> list[dict]:
    """The character's shipments ready to leave (or due within the horizon). jobs: (pk, inputs, scheduled_for)."""
    from apps.espionage.services.travel import archive_level, island_distance, journey_seconds

    moment = int((now or timezone.now()).timestamp())
    by_id = {str(c.get("id")): c for c in cities if isinstance(c, dict)} if isinstance(cities, list) else {}
    out = []
    for pk, raw, scheduled in jobs:
        d = _inputs(raw)
        at = max(moment, int(scheduled.timestamp())) if scheduled else moment
        if str(pk) == str(exclude) or d.get("monitor_mode") or at > moment + horizon:
            continue
        total = sum(max(0, _int(d.get(k))) for k in ("wood", "wine", "marble", "crystal", "sulfur"))
        a, b = by_id.get(str(d.get("from_city"))), by_id.get(str(d.get("to_city")))
        if total <= 0 or not a or not b:
            continue
        big = bool(d.get("use_freighters"))
        ships = math.ceil(total / (50_000 if big else 500))
        if _int(d.get("max_ships")):
            ships = min(ships, _int(d.get("max_ships")))
        distance = island_distance((_int(a.get("x")), _int(a.get("y"))), (_int(b.get("x")), _int(b.get("y"))))
        seconds = max(SHORTEST, journey_seconds(distance, 60, archive_level(a))) * (20 if big else 1)
        kind = "build" if d.get("construction_support") else "share" if d.get("distribution_route") else "ship"
        out.append({"kind": kind, "at": at, "seconds": seconds, "ships": ships, "freighters": big,
                    "origin": str(a.get("name") or ""), "target": str(b.get("name") or "")})
    return sorted(out, key=lambda x: x["at"])


def with_bonus(leg, effect=1.0) -> float:
    """The trip with the bonus on; the game never makes a transport take less than ten minutes."""
    fast = leg["seconds"] / (1 + effect)
    return fast if leg["kind"].startswith("raid") else min(leg["seconds"], max(SHORTEST, fast))


def _weight(leg) -> float:
    ships = RAID_WEIGHT if leg["kind"].startswith("raid") else leg["ships"] * (FREIGHTER_WEIGHT if leg["freighters"] else 1)
    return ships * (leg["seconds"] - with_bonus(leg))


def _within(legs, start) -> float:
    return sum(_weight(leg) for leg in legs if start <= leg["at"] < start + WINDOW)


def large(leaving, rules, base, free=None) -> tuple[bool, str]:
    """Do the ships about to leave together make a large shipment, by the organization's own rule?"""
    merchants = sum(x["ships"] for x in leaving if not x["freighters"])
    freighters = sum(x["ships"] for x in leaving if x["freighters"])
    if free is not None:
        merchants = min(merchants, max(0, free))
    fleet, big_fleet = _int(base.get("max_transporters")), _int(base.get("max_freighters"))
    need = max(rules["min_ships"], math.ceil(rules["ship_share"] * fleet / 100))
    big_need = max(rules["min_freighters"], math.ceil(rules["freighter_share"] * big_fleet / 100))
    if big_fleet and freighters >= big_need:
        return True, f"{freighters} cargueiro{'s' if freighters > 1 else ''} saindo"
    if fleet and merchants >= need:
        return True, f"{merchants} barcos saindo"
    return False, f"{merchants or freighters} de {need if merchants or not freighters else big_need} barcos"


# ── the decision ─────────────────────────────────────────────────────────────

def _rows(game_account_id):
    from apps.jobs.models import Job

    raids, sends = [], []
    for pk, code, raw, scheduled in Job.objects.filter(
            game_account_id=game_account_id, action_code__in=(2, 1008), status__in=ACTIVE_JOBS
    ).values_list("pk", "action_code", "inputs_json", "scheduled_for"):
        if code == 2:
            sends.append((pk, raw, scheduled))
        else:
            raids.append((str(pk), raw, scheduled))
    return raids, sends


def last_until(game_account_id) -> int:
    from apps.game.models import SeaDeparture

    row = SeaDeparture.objects.filter(game_account_id=game_account_id, activated=True).order_by("-sailed_at").first()
    return int(row.bonus_until.timestamp()) if row and row.bonus_until else 0


def decide(job, *, kind, ships=0, freighters=False, seconds=0, free=None, sails_at=0, now=None) -> dict:
    """What to do right before a departure: {"activate": [{"name", "city_id"}], "state", "left", "reason"}.
    kind: ship | raid_out | raid_back; seconds: the trip without the bonus; free: merchant ships it may use."""
    from apps.game.models import AccountSnapshot

    from .miracle_rules import agent_rules

    moment = int((now or timezone.now()).timestamp())
    game_account = job.game_account
    snapshot = AccountSnapshot.objects.filter(game_account=game_account).only("cities", "base_snapshot").first()
    cities = (snapshot.cities if snapshot else None) or []
    base = (snapshot.base_snapshot if snapshot else None) or {}
    rules = agent_rules(getattr(job.account, "organization", None), game_account.pk)
    raid = kind.startswith("raid")
    names = rules["troop_miracles"] if raid else rules["speed_miracles"] if rules["speed_on_shipments"] else []
    state = temple_state(cities, now=now, last_until=last_until(game_account.pk))
    answer = {"activate": [], "state": state["state"], "left": 0, "reason": "", "effect": state["effect"]}
    if state["state"] == "active":
        answer["left"] = state["until"] - moment
    elif state["state"] == "regen":
        answer["left"] = state["ready_at"] - moment

    raids, sends = _rows(game_account.pk)
    leaving = shipments(sends, cities, now, exclude=job.pk)
    if not raid:
        leaving.append({"kind": "ship", "at": moment, "seconds": _int(seconds), "ships": max(1, _int(ships)),
                        "freighters": bool(freighters), "origin": "", "target": ""})
    big, why = large(leaving, rules, base, None if free is None else _int(free))

    if POSEIDON in names and state["state"] == "ready":
        legs = raid_legs([(raw, at) for pk, raw, at in raids if not (raid and pk == str(job.pk))], now)
        own = {}
        if raid:                              # this very departure: it is not one to keep the miracle for
            own = {"kind": kind, "at": max(moment, _int(sails_at)), "seconds": _int(seconds)}
            legs.append(own)
            if kind == "raid_out":
                legs.append({"kind": "raid_back", "at": moment + _int(seconds) // 2 + LOADING, "seconds": _int(seconds)})
        legs = [leg for leg in legs if leg["at"] < moment + AHEAD]
        gain = sum(map(_weight, leaving))
        here = _within(legs, moment) + (gain if big else 0)
        # kept only when coordinated, and for raids that may activate it when their turn comes
        keep = rules["mode"] == "coordinated" and POSEIDON in rules["troop_miracles"]
        starts = [leg["at"] for leg in legs if leg is not own and leg["at"] > moment] if keep else []
        later = max(((_within(legs, at), at) for at in starts), default=(0, 0))
        if not (big and gain) and not (raid and _int(seconds) >= LONG_LEG):
            answer.update(state="small", reason="viagem curta" if raid or big else why)
        elif here < later[0]:
            answer.update(state="kept", left=later[1] - moment, reason=f"guardado para o saque, em {human(later[1] - moment)}")
        else:
            answer["activate"].append({"name": POSEIDON, "city_id": state["city_id"]})
            answer["reason"] = why if big and gain else "ida do saque" if kind == "raid_out" else "volta do saque"
    elif POSEIDON not in names and state["state"] == "ready":
        answer.update(state="off")
    if not raid and HERMES in names and big and (rules["independent_miracles"] or not answer["activate"]):
        hermes = temple_state(cities, HERMES, now=now)
        if hermes["state"] == "ready":
            answer["activate"].append({"name": HERMES, "city_id": hermes["city_id"]})
    return answer


# ── what left, and what it saved ─────────────────────────────────────────────

def record(job, data: dict, now=None):
    """One departure as the game showed it. Only characters with a Poseidon temple keep them."""
    from apps.game.models import AccountSnapshot, SeaDeparture

    sailed = now or timezone.now()
    game_account = job.game_account
    snapshot = AccountSnapshot.objects.filter(game_account=game_account).only("cities").first()
    state = temple_state((snapshot.cities if snapshot else None) or [], now=sailed, last_until=last_until(game_account.pk))
    kind = str(data.get("kind") or "")
    seconds, normal = _int(data.get("seconds")), _int(data.get("normal_seconds"))
    if state["state"] == "none" or seconds <= 0 or kind not in SeaDeparture.KINDS:
        return None
    activated = bool(data.get("activated"))
    boosted = data.get("boosted")
    if normal and boosted is None:
        boosted = seconds < normal * 0.9
    elif boosted is None:
        boosted = activated or state["state"] == "active"
    if not normal:
        normal = round(seconds * (1 + state["effect"])) if boosted else seconds
    until = None
    if activated:
        until = sailed + timedelta(seconds=WINDOW - min(WINDOW, max(0, _int(data.get("activated_ago")))))
    elif boosted and state["until"]:
        until = datetime.fromtimestamp(state["until"], tz=sailed.tzinfo)
    row = SeaDeparture.objects.create(
        game_account=game_account, job_id=job.pk, kind=kind, origin_id=str(data.get("origin_id") or "")[:20],
        target_id=str(data.get("target_id") or "")[:20], ships=max(0, min(32000, _int(data.get("ships")))),
        freighters=bool(data.get("freighters")), seconds=seconds, normal_seconds=max(normal, seconds),
        loading_seconds=max(0, _int(data.get("loading_seconds"))), boosted=bool(boosted), activated=activated,
        state=str(data.get("state") or state["state"])[:12], reason=str(data.get("reason") or "")[:120],
        left_seconds=max(0, _int(data.get("left"))), sailed_at=sailed, bonus_until=until)
    if activated:
        SeaDeparture.objects.filter(game_account=game_account, sailed_at__lt=sailed - timedelta(days=KEEP_DAYS)).delete()
    return row


def saved_by_period(game_account_ids, now=None) -> dict[str, list]:
    """{game account: [(key, label, total, shipments, raid out, raid back, activations)]}, times already written out."""
    from apps.game.models import SeaDeparture

    moment, sums = now or timezone.now(), {}
    for key, _label, days in PERIODS:
        rows = (SeaDeparture.objects.filter(game_account_id__in=list(game_account_ids), boosted=True,
                                            sailed_at__gte=moment - timedelta(days=days))
                .values("game_account_id", "kind").order_by()
                .annotate(normal=Sum("normal_seconds"), real=Sum("seconds")))
        for row in rows:
            sums.setdefault(str(row["game_account_id"]), {}).setdefault(key, {})[row["kind"]] = row["normal"] - row["real"]
    # an activation is one end of the bonus, whoever asked for it (its departures may differ by a few minutes)
    last = {}
    for ga, until in (SeaDeparture.objects.filter(
            game_account_id__in=list(game_account_ids), bonus_until__gte=moment - timedelta(days=PERIODS[-1][2]))
            .order_by("game_account_id", "bonus_until").values_list("game_account_id", "bonus_until").distinct()):
        if ga in last and until - last[ga] < timedelta(minutes=30):
            continue
        last[ga] = until
        for key, _label, days in PERIODS:
            if until >= moment - timedelta(days=days):
                bucket = sums.setdefault(str(ga), {}).setdefault(key, {})
                bucket["uses"] = bucket.get("uses", 0) + 1
    out = {}
    for ga in map(str, game_account_ids):
        out[ga] = []
        for key, label, _days in PERIODS:
            b = sums.get(ga, {}).get(key, {})
            parts = [b.get(k, 0) for k in ("ship", "raid_out", "raid_back")]
            out[ga].append((key, label, human(sum(parts)), *map(human, parts), b.get("uses", 0)))
    return out


ICONS = {"raid_out": "bi-fire", "raid_back": "bi-fire", "build": "bi-building", "share": "bi-arrow-repeat", "ship": "bi-box-seam"}


def panel(snapshot, raids, sends, rules, past, names=None, until=0, now=None) -> dict | None:
    """The Poseidon block of Movimentos > Transportes; None without the temple."""
    cities = (snapshot.cities if snapshot else None) or []
    state = temple_state(cities, now=now, last_until=until)
    if state["state"] == "none":
        return None
    moment = int((now or timezone.now()).timestamp())
    base = snapshot.base_snapshot or {}
    legs = raid_legs(raids, now, names) if POSEIDON in rules["troop_miracles"] or state["state"] == "active" else []
    sending = shipments(sends, cities, now, horizon=12 * 3600)
    if state["state"] == "active":
        start, end = moment, state["until"]
    else:
        ready, best = max(moment, state["ready_at"]), (0, 0)
        starts = [leg["at"] for leg in legs if leg["at"] >= ready and leg["seconds"] >= LONG_LEG]
        if POSEIDON in rules["speed_miracles"] and rules["speed_on_shipments"]:
            for first in sending:
                together = [s for s in sending if first["at"] <= s["at"] < first["at"] + TOGETHER]
                if first["at"] >= ready and large(together, rules, base)[0]:
                    starts.append(first["at"])
        for at in starts:
            value = _within([leg for leg in legs + sending if leg["at"] < moment + 12 * 3600], at)
            if value > best[0]:
                best = (value, at)
        if rules["mode"] == "first" and starts:
            best = (1, min(starts))
        start, end = best[1], best[1] + WINDOW
    going = sorted((leg for leg in legs + sending if start and start <= leg["at"] < end), key=lambda x: x["at"])
    trips = [{"icon": ICONS[leg["kind"]], "raid": leg["kind"].startswith("raid"), "origin": leg["origin"], "target": leg["target"],
              "normal": human(leg["seconds"]), "fast": human(with_bonus(leg, state["effect"])), "at": leg["at"]} for leg in going]
    saves = sum(leg["seconds"] - with_bonus(leg, state["effect"]) for leg in going)
    return {"state": state["state"], "manual": rules["mode"] == "manual", "until": state["until"], "ready_at": state["ready_at"], "start": start, "end": end,
            "next": trips[:8], "more": max(0, len(trips) - 8), "saves": human(saves) if saves >= 60 else "", "past": past}


def tag_rows(moves, departures) -> None:
    """Marks the movements on their way that left with the bonus with the time it takes off."""
    for row in moves.get("transports", []) + moves.get("military", []):
        for d in departures:
            back = d.kind == "raid_back"
            route = (d.target_id, d.origin_id) if back else (d.origin_id, d.target_id)
            if (row["kind"] == "plunder") != d.kind.startswith("raid") or row["returning"] != back:
                continue
            if (row["origin"]["city_id"], row["target"]["city_id"]) != route or not row["arrives_at"]:
                continue
            loaded = d.sailed_at.timestamp() + d.loading_seconds
            if min(abs(loaded - row["arrives_at"]), abs(loaded + d.seconds - row["arrives_at"])) <= 150:
                row["sea_saved"] = human(d.normal_seconds - d.seconds)
                break


class for_panel:
    """What the Painel do Jogo needs for all its characters, in a handful of queries."""

    def __init__(self, game_account_ids, now=None):
        from apps.game.models import SeaDeparture
        from apps.jobs.models import Job

        self.now = now or timezone.now()
        ids = [str(pk) for pk in game_account_ids]
        self.raids, self.sends, self.rules = {}, {}, {}
        for pk, ga, code, raw, scheduled in Job.objects.filter(
                game_account_id__in=ids, action_code__in=(2, 1008), status__in=ACTIVE_JOBS
        ).values_list("pk", "game_account_id", "action_code", "inputs_json", "scheduled_for"):
            if code == 2:
                self.sends.setdefault(str(ga), []).append((pk, raw, scheduled))
            else:
                self.raids.setdefault(str(ga), []).append((raw, scheduled))
        self.past = saved_by_period(ids, self.now)
        self.recent, self.until = {}, {}
        for d in SeaDeparture.objects.filter(game_account_id__in=ids, boosted=True, sailed_at__gte=self.now - timedelta(days=1)):
            self.recent.setdefault(str(d.game_account_id), []).append(d)
            if d.activated and d.bonus_until:
                self.until[str(d.game_account_id)] = max(self.until.get(str(d.game_account_id), 0), int(d.bonus_until.timestamp()))

    def block(self, game_account, account, snapshot, moves):
        from apps.jobs.services.raid_ships import target_names

        from .miracle_rules import character_rules, rules_for

        ga = str(game_account.pk)
        if temple_state(snapshot.cities, now=self.now)["state"] == "none":
            return None
        if account.organization_id not in self.rules:
            self.rules[account.organization_id] = rules_for(account.organization)
        tag_rows(moves, self.recent.get(ga, []))
        raids = self.raids.get(ga, [])
        names = {str(c.get("id")): str(c.get("name") or "") for c in snapshot.cities or [] if isinstance(c, dict)}
        if raids:
            targets = target_names(game_account.server_id, [str(_inputs(raw).get("target_city_id") or "") for raw, _at in raids])
            names = {**{k: v.rsplit(" (", 1)[0] for k, v in targets.items()}, **names}
        return panel(snapshot, raids, self.sends.get(ga, []), character_rules(self.rules[account.organization_id], ga), self.past.get(ga, []),
                     names, self.until.get(ga, 0), self.now)
