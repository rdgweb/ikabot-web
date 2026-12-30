"""N-361: random rest of a sub-account -- to look less constant, it stays offline from time to time.

Every few hours-to-days (drawn per sub-account) it rests for a few hours (drawn too): no login, its jobs wait and come
back spread out. The agent already asks the hub before every login (the login wait of N-337); the rest is told
through that same answer, so nothing changes in the agent. Only the "Acordar agora" button ends a rest early.

A rest that would hurt is put off: the login already waiting, vacation, an attack on its way, a general market
purchase still sailing, or wine running out before the rest ends (then the rest is shortened, or put off).

N-436: in the last days of the piracy ranking an account with its piracy job on does not rest at all.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

PUT_OFF = timedelta(minutes=30)          # a rest put off is tried again after this
WINE_MARGIN_HOURS = 2                    # wine must last the rest plus this
SHORTEST_REST_HOURS = 2                  # shortened by the wine below this, the rest is put off instead
RETURN_SPREAD_SECONDS = (5 * 60, 25 * 60)  # each job's return after the rest (the agent adds 0-15 min more)
LOG_SIZE = 30
WAKE_WINDOW = timedelta(minutes=45)      # jobs pushed by the rest land within this after its end


PIRATE_ACTION = 17
PIRACY_WINDOW_HOURS = 72                 # when the job does not say
PIRACY_LONGEST_RANKING = timedelta(days=35)
PIRACY_NOTE = "suspenso na reta final da pirataria"      # rest_note begins with it while the exception lasts


def piracy_window(ga, now=None) -> tuple[datetime, datetime] | None:
    """N-436: (start, end) of the ranking's last days for an account whose piracy job is on, or None. The size is the
    job's own "Fase final"; the end comes from the ranking the job last read. Over = None, until the next reading."""
    import json

    from apps.jobs.models import Job

    now = now or timezone.now()
    raw = (Job._base_manager.filter(game_account=ga, action_code=PIRATE_ACTION, status__in=("queued", "scheduled", "running"))
           .order_by("-created_at").values_list("inputs_json", flat=True).first())
    try:
        inputs = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        left, read = int(inputs.get("piracy_highscore_time_left") or 0), int(inputs.get("piracy_highscore_updated_at") or 0)
        hours = int(inputs.get("final_phase_hours") or PIRACY_WINDOW_HOURS)
    except (AttributeError, TypeError, ValueError):
        return None
    if left <= 0 or read <= 0 or hours <= 0:
        return None
    end = datetime.fromtimestamp(read + left, tz=dt_timezone.utc)
    if not now < end <= now + PIRACY_LONGEST_RANKING:
        return None
    return end - timedelta(hours=hours), end


def _draw_hours(low, high) -> float:
    low, high = sorted((max(1, int(low or 1)), max(1, int(high or 1))))
    return random.uniform(low, high)


def schedule_next(ga, now) -> None:
    # Prefer 22:00–06:00 local time within the configured interval. Sample in
    # elapsed time so a change of UTC offset never violates the user's bounds.
    low, high = sorted((ga.rest_every_min_hours, ga.rest_every_max_hours))
    start = now + timedelta(hours=low)
    end = now + timedelta(hours=high)
    zone = timezone.get_default_timezone()
    night = []
    day = timezone.localtime(start, zone).date() - timedelta(days=1)
    while day <= timezone.localtime(end, zone).date():
        evening = timezone.datetime.combine(day, timezone.datetime.min.time(), tzinfo=zone).replace(hour=22)
        a = max(start, evening.astimezone(now.tzinfo))
        b = min(end, (evening + timedelta(hours=8)).astimezone(now.tzinfo))
        if a < b:
            night.append((a, (b - a).total_seconds()))
        day += timedelta(days=1)
    if night:
        a, seconds = random.choices(night, weights=[length for _, length in night])[0]
        ga.rest_next_at = a + timedelta(seconds=random.random() * seconds)
    else:
        ga.rest_next_at = now + timedelta(hours=_draw_hours(low, high))


def _wine_hours_left(city: dict, elapsed_hours: float) -> float | None:
    def num(value):
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    tradegood = int(num(city.get("produced_tradegood", city.get("tradegood", 0))))
    production = num(city.get("tradegood_production_per_hour")) if tradegood == 1 else 0.0
    net = production - num(city.get("wine_consumption"))
    wine = num(city.get("wine"))
    if net >= 0 or wine <= 0:
        return None
    return wine / abs(net) - elapsed_hours


def put_off_reason(ga, now, length_hours: float) -> tuple[str, object, float]:
    """(reason, until, length): a reason means the rest does not begin now; length may come back shortened."""
    from apps.game.models import AccountSnapshot
    from apps.game.services.movements import account_movements
    from apps.game.services.vacation import read_vacation_state
    from apps.market.follow_up import still_sailing
    from apps.market.models import PublicMarketPurchase

    if ga.login_blocked_until and ga.login_blocked_until > now:
        return "login em espera", ga.login_blocked_until, length_hours
    window = piracy_window(ga, now)
    if window:                                          # a rest never runs into the last days of the ranking
        room = (window[0] - now).total_seconds() / 3600
        if room < SHORTEST_REST_HOURS:
            return "reta final da pirataria perto", window[0], length_hours
        length_hours = min(length_hours, room)
    snapshot = AccountSnapshot.objects.filter(game_account=ga).first()
    if snapshot is not None:
        if read_vacation_state(snapshot.base_snapshot)["active"]:
            return "férias", None, length_hours
        cities = [c for c in (snapshot.cities if isinstance(snapshot.cities, list) else []) if isinstance(c, dict)]
        moves = account_movements(snapshot.movements or {}, [c.get("id") for c in cities], now=now)
        if any(int(row.get("arrives_at") or 0) > now.timestamp() for row in moves["hostile"]):
            return "ataque chegando", None, length_hours
        elapsed = max(0.0, (now - snapshot.updated_at).total_seconds() / 3600) if snapshot.updated_at else 0.0
        for city in cities:
            left = _wine_hours_left(city, elapsed)
            if left is None or left >= length_hours + WINE_MARGIN_HOURS:
                continue
            if left - WINE_MARGIN_HOURS < SHORTEST_REST_HOURS:
                return f"vinho acaba em {city.get('name') or city.get('id')}", None, length_hours
            length_hours = left - WINE_MARGIN_HOURS
    if PublicMarketPurchase.objects.filter(still_sailing(now), order__game_account=ga).exists():
        return "compra do mercado a caminho", None, length_hours
    return "", None, length_hours


def _log(ga, entry: dict) -> None:
    ga.rest_log = ([entry] + list(ga.rest_log or []))[:LOG_SIZE]


def _close_log(ga, end, by: str) -> None:
    log = list(ga.rest_log or [])
    if log and not log[0].get("end"):
        log[0] = {**log[0], "end": end.isoformat(), "by": by}
        ga.rest_log = log


FIELDS = ["rest_next_at", "rest_started_at", "rest_until", "rest_note", "rest_log"]


def advance(ga, now=None) -> None:
    """Move the rest forward: end the one that is over, begin the one that is due (or put it off)."""
    from apps.accounts.models import GameAccount

    now = now or timezone.now()
    if not ga.rest_enabled:
        return
    with transaction.atomic():
        locked = GameAccount._base_manager.select_for_update().get(pk=ga.pk)
        if not locked.rest_enabled:
            return
        ended = bool(locked.rest_until and locked.rest_until <= now)
        if ended:
            _close_log(locked, locked.rest_until, "fim")
            locked.rest_until = locked.rest_started_at = None
            schedule_next(locked, now)
        before = [getattr(locked, f) for f in FIELDS]
        if locked.rest_until is None:
            suspended = locked.rest_note.startswith(PIRACY_NOTE)
            window = piracy_window(locked, now)
            if window and window[0] <= now:
                locked.rest_next_at = window[1] + PUT_OFF
                locked.rest_note = f"{PIRACY_NOTE}, até {timezone.localtime(window[1]):%d/%m %H:%M}"
                if not suspended:
                    _log(locked, {"start": now.isoformat(), "end": now.isoformat(), "by": PIRACY_NOTE})
            elif suspended:
                # the ranking turned, or the piracy job stopped: the usual interval counts again from now
                locked.rest_note = ""
                schedule_next(locked, now)
                _log(locked, {"start": now.isoformat(), "end": now.isoformat(), "by": "descanso retomado: fim da reta final da pirataria"})
        if locked.rest_until is None:
            if locked.rest_next_at is None:
                schedule_next(locked, now)
            elif locked.rest_next_at <= now:
                length = _draw_hours(locked.rest_length_min_hours, locked.rest_length_max_hours)
                reason, until, length = put_off_reason(locked, now, length)
                if reason:
                    locked.rest_next_at = max(until or now, now) + PUT_OFF
                    locked.rest_note = f"adiado: {reason}"
                else:
                    locked.rest_started_at = now
                    locked.rest_until = now + timedelta(hours=length)
                    locked.rest_note = ""
                    _log(locked, {"start": now.isoformat(), "planned_end": locked.rest_until.isoformat()})
        if ended or [getattr(locked, f) for f in FIELDS] != before:
            locked.save(update_fields=FIELDS + ["updated_at"])
    for field in FIELDS:
        setattr(ga, field, getattr(locked, field))


def login_hold_until(ga, now=None):
    """The moment this sub-account may log in again because of its rest, or None. Each call draws a new spread, so
    the jobs held by the rest come back scattered instead of all at once."""
    now = now or timezone.now()
    advance(ga, now)
    if not (ga.rest_enabled and ga.rest_until and ga.rest_until > now):
        return None
    return ga.rest_until + timedelta(seconds=random.randint(*RETURN_SPREAD_SECONDS))


def wake(ga, *, by: str, now=None) -> int:
    """End the rest now ("Acordar agora", or the rest turned off) and bring back the jobs it pushed. Returns how many."""
    from apps.accounts.models import GameAccount
    from apps.jobs.models import Job

    now = now or timezone.now()
    with transaction.atomic():
        locked = GameAccount._base_manager.select_for_update().get(pk=ga.pk)
        until = locked.rest_until
        if not until or until <= now:
            return 0
        _close_log(locked, now, by)
        locked.rest_until = locked.rest_started_at = None
        locked.rest_note = ""
        schedule_next(locked, now)
        locked.save(update_fields=FIELDS + ["updated_at"])
        pushed = list(Job._base_manager.filter(
            game_account=locked, status__in=("queued", "scheduled"),
            scheduled_for__gte=until, scheduled_for__lte=until + WAKE_WINDOW,
        ).values_list("pk", flat=True))
        for pk in pushed:
            Job._base_manager.filter(pk=pk).update(scheduled_for=now + timedelta(seconds=random.randint(30, 8 * 60)))
    for field in FIELDS:
        setattr(ga, field, getattr(locked, field))
    return len(pushed)


def sweep_piracy(node, now=None) -> int:
    """N-436: from the node's heartbeat. An account still resting when the last days begin (the piracy job was turned
    on, or its window grew, during the rest) is woken; the others enter and leave the exception without a login."""
    from apps.accounts.models import GameAccount

    now = now or timezone.now()
    woken = 0
    for ga in GameAccount._base_manager.filter(account__node=node, rest_enabled=True):
        if ga.rest_until and ga.rest_until > now:
            window = piracy_window(ga, now)
            if not (window and window[0] <= now):
                continue
            wake(ga, by=PIRACY_NOTE, now=now)
            woken += 1
        advance(ga, now)
    return woken


def configure(ga, *, enabled: bool, every=(24, 48), length=(4, 8), by: str = "", now=None) -> None:
    """Save the rest settings of one sub-account. Turning it on draws the first rest; off ends a rest in course."""
    now = now or timezone.now()

    def pair(values, low, high):
        a, b = (max(low, min(high, int(v))) for v in values)
        return min(a, b), max(a, b)

    was_enabled = ga.rest_enabled
    if not enabled and ga.rest_until and ga.rest_until > now:
        wake(ga, by=by or "desligado", now=now)
    ga.rest_enabled = bool(enabled)
    ga.rest_every_min_hours, ga.rest_every_max_hours = pair(every, 6, 336)
    ga.rest_length_min_hours, ga.rest_length_max_hours = pair(length, 1, 24)
    if enabled and not was_enabled:
        schedule_next(ga, now)
        ga.rest_note = ""
    if not enabled:
        ga.rest_next_at = None
    ga.save(update_fields=["rest_enabled", "rest_every_min_hours", "rest_every_max_hours", "rest_length_min_hours",
                           "rest_length_max_hours", "rest_next_at", "rest_note", "updated_at"])


def card_rest(ga, now=None) -> dict | None:
    """What the Painel do Jogo card shows: resting (until, since) or the next one, or None when off."""
    now = now or timezone.now()
    if not ga.rest_enabled:
        return None
    resting = bool(ga.rest_until and ga.rest_until > now)
    local = timezone.localtime
    return {
        "piracy": ga.rest_note if not resting and ga.rest_note.startswith(PIRACY_NOTE) else "",
        "resting": resting,
        "until": ga.rest_until if resting else None,
        "until_text": local(ga.rest_until).strftime("%d/%m %H:%M") if resting else "",
        "since_text": local(ga.rest_started_at).strftime("%d/%m %H:%M") if resting and ga.rest_started_at else "",
        "next_text": local(ga.rest_next_at).strftime("%d/%m %H:%M") if not resting and ga.rest_next_at else "",
        "note": ga.rest_note,
    }
