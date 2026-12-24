"""N-337: the login wait of a game account, told on the Painel do Jogo — why, since when, until when, what comes next.

The agent asks the hub to hold an account's login after a failure (apps.jobs.api.agent.GameAccountLoginCooldownView);
this turns that state into what the card shows.
"""
from __future__ import annotations

from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone

from apps.proxy.maintenance import is_proxy_side_failure

# Login block after a proxy failure (N-96). The proxy is our infrastructure, not the
# game punishing the account: while the hub repairs the proxies the account waits a
# few minutes, and a proxy problem that persists never grows past a short ceiling.
PROXY_REPAIR_WAIT = timedelta(minutes=3)
PROXY_REPAIR_ATTEMPTS = 3            # consecutive proxy failures answered with the short wait
PROXY_BACKOFF_MAX_HOURS = 2

KIND_BY_MODE = {"record_400": "login400", "record_proxy": "proxy", "record_conflict": "conflict"}

REASONS = {
    "hub": ("Hub fora do ar por instantes", "bi-hdd-network"),
    "proxy": ("Proxy não respondeu", "bi-shield-exclamation"),
    "lobby": ("Lobby do jogo não respondeu", "bi-cloud-slash"),
    "login400": ("Jogo recusou o login", "bi-x-octagon"),
    "conflict": ("Login aberto em outro lugar", "bi-people"),
    "credentials": ("GameForge recusou o login", "bi-key"),
}


def proxy_block_duration(level: int, *, proxy_side: bool) -> timedelta:
    """How long a proxy failure blocks logins, given how many came in a row."""
    if proxy_side and level <= PROXY_REPAIR_ATTEMPTS:
        return PROXY_REPAIR_WAIT
    hours = level - PROXY_REPAIR_ATTEMPTS if proxy_side else level
    return timedelta(hours=max(1, min(PROXY_BACKOFF_MAX_HOURS, hours)))


def conflict_block_duration(level: int) -> timedelta:
    """GitHub #3: the lobby account is open elsewhere — 10, 20, 40, 60 min."""
    return timedelta(minutes=min(60, 10 * 2 ** (max(1, level) - 1)))


def block_duration(kind: str, level: int, reason: str = "") -> timedelta:
    level = max(1, int(level or 1))
    if kind == "conflict":
        return conflict_block_duration(level)
    if kind == "proxy":
        return proxy_block_duration(level, proxy_side=is_proxy_side_failure(reason))
    return timedelta(hours=level)


def _hub_hosts() -> set[str]:
    hosts = {"hub"}
    for host in getattr(settings, "ALLOWED_HOSTS", []) or []:
        host = str(host or "").strip().lstrip(".").lower()
        if host and host != "*" and host not in {"localhost", "127.0.0.1", "testserver"}:
            hosts.add(host)
    public = urlsplit(getattr(settings, "HUB_PUBLIC_URL", "") or "").hostname
    if public:
        hosts.add(public.lower())
    return hosts


def guess_kind(reason: str) -> str:
    """The kind of an older block, recorded before the kind was kept: read from the reason text."""
    text = str(reason or "").lower()
    if "status=409" in text:
        return "conflict"
    if "status=400" in text or "loginlink 400" in text:
        return "login400"
    return "proxy"


def reason_code(kind: str, reason: str) -> str:
    kind = kind or guess_kind(reason)
    text = str(reason or "").lower()
    if kind == "conflict" and ("credentials_invalid" in text or "invalid credentials" in text):
        return "credentials"             # N-318: a 409 that refuses the login is not a lobby open elsewhere
    if kind in {"conflict", "login400"}:
        return kind
    if any(f"//{host}" in text or f"host='{host}'" in text for host in _hub_hosts()):
        return "hub"
    return "proxy" if is_proxy_side_failure(reason) else "lobby"


def human_wait(span: timedelta) -> str:
    minutes = int(round(span.total_seconds() / 60))
    if minutes < 60:
        return f"{max(1, minutes)} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h" if not rest else f"{hours}h{rest:02d}"


def _clock(moment, now) -> str:
    """18:59 today, 13/12 18:59 on another day — in the hub's time zone."""
    local, today = timezone.localtime(moment), timezone.localtime(now)
    return local.strftime("%H:%M") if local.date() == today.date() else local.strftime("%d/%m %H:%M")


def login_hold(game_account, *, now=None, waiting_jobs: int = 0) -> dict | None:
    """What the card shows while the account's login waits; None when it does not."""
    now = now or timezone.now()
    until = game_account.login_blocked_until
    if not until or until <= now:
        return None
    reason = game_account.login_block_reason or ""
    kind = game_account.login_block_kind or guess_kind(reason)
    level = max(1, int(game_account.login_block_backoff_hours or 1))
    since = game_account.login_blocked_at or (until - block_duration(kind, level, reason))
    code = reason_code(kind, reason)
    label, icon = REASONS[code]
    return {
        "until": until,
        "since": since,
        "until_text": _clock(until, now),
        "since_text": _clock(since, now),
        "failures": level,
        "code": code,
        "label": label,
        "icon": icon,
        "next_wait": human_wait(block_duration(kind, level + 1, reason)),
        "waiting_jobs": int(waiting_jobs or 0),
    }


def decorate_cards(cards: list[dict]) -> list[dict]:
    """Each Painel do Jogo card gets its "login_hold" (or None), read fresh on every visit — the panel itself is cached
    for a minute, and a wait that ended must not keep showing."""
    from apps.accounts.models import GameAccount
    from apps.jobs.models import Job
    from django.db.models import Count

    now = timezone.now()
    ids = [card.get("game_account_id") for card in cards if card.get("game_account_id")]
    held = {str(ga.pk): ga for ga in GameAccount.objects.filter(pk__in=ids, login_blocked_until__gt=now)} if ids else {}
    waiting = {}
    if held:
        waiting = {
            str(row["game_account_id"]): row["n"]
            for row in Job.objects.filter(game_account_id__in=list(held), status__in=["queued", "scheduled"])
            .values("game_account_id").annotate(n=Count("pk"))
        }
    from apps.accounts.services.rest import card_rest

    resting = {str(ga.pk): ga for ga in GameAccount.objects.filter(pk__in=ids, rest_enabled=True)} if ids else {}
    for card in cards:
        ga = held.get(str(card.get("game_account_id")))
        card["login_hold"] = login_hold(ga, now=now, waiting_jobs=waiting.get(str(ga.pk), 0)) if ga else None
        rest_ga = resting.get(str(card.get("game_account_id")))
        card["rest"] = card_rest(rest_ga, now=now) if rest_ga else None      # N-361
    return cards
