"""Trade guard for IP-sharing partners.

Checked when the agent reports "running" (JobStatusView): a job that breaks the
rule is cancelled, the reason goes to its log and the agent gets 409 (it does not
run). Any error here lets the job through.

Partner = another active subaccount on the same server_id, in the same lobby
(Account) or in a lobby on the same node; plus an active IP-sharing agreement read
from the game, and the same proxy or exit IP. An outside player with an agreement
counts by Player-ID (step 1 only). Only subaccounts with partners are checked.

Step 1 - contact between partners: the counterpart is a partner -> blocked.
Step 2 - third account Y (Player-ID):
  a) triangulation: partner X has a queued/scheduled/running job with Y, or
     ships moving (snapshot of actions 13/38) from/to Y -> blocked;
  b) resale through Y: partner X finished a job less than RESALE_DAYS days ago
     with Y and the same resource (resource_idx) or unit (unit_id) -> blocked;
  c) owner of Y's city unknown (snapshots, world dump, movements)
     -> blocked until the island dump runs.

Counterpart per action:
  8, 804  seller_city_id        811  buyer_city_id
  1008    target_city_id        15   target_owner_id / target_city_id
  801     seller_game_account_id / seller_city_id
  802     buyer_game_account_id (when present)
  807     offers[].producer_ga_id
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from types import SimpleNamespace

from django.utils import timezone

logger = logging.getLogger(__name__)

RESALE_DAYS = 7

CITY_ACTIONS = {8: ("seller_city_id",), 804: ("seller_city_id",), 811: ("buyer_city_id",),
                1008: ("target_city_id",), 15: ("target_city_id",), 801: ("seller_city_id",)}
PLAYER_ACTIONS = {15: ("target_owner_id",)}
SUBACCOUNT_ACTIONS = {801: ("seller_game_account_id",), 802: ("buyer_game_account_id",)}
GUARDED_ACTIONS = set(CITY_ACTIONS) | set(PLAYER_ACTIONS) | set(SUBACCOUNT_ACTIONS) | {807}
ACTIVE = ("queued", "scheduled", "running")


def _s(value) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _inputs(job) -> dict:
    try:
        data = json.loads(job.inputs_json or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


class _World:
    """Maps of one server_id: the hub's subaccounts, cities and ship movements."""

    def __init__(self, server_id: str):
        from apps.accounts.models import GameAccount
        from apps.game.models import AccountSnapshot
        self.server_id = server_id
        self.gas = {str(g.pk): g for g in GameAccount._base_manager.filter(server_id=server_id).select_related("account")}
        self.ga_by_player = {_s(g.lobby_account_id): g for g in self.gas.values() if _s(g.lobby_account_id)}
        self.ga_by_city: dict = {}
        self.owner_by_city: dict = {}
        self.movements: dict = {}
        for snap in AccountSnapshot._base_manager.filter(game_account_id__in=list(self.gas)).only(
                "game_account_id", "cities", "movements"):
            ga = self.gas.get(str(snap.game_account_id))
            raw = snap.cities or {}
            cities = raw if isinstance(raw, list) else list(raw.values()) if isinstance(raw, dict) else []
            for c in cities:
                if isinstance(c, dict) and _s(c.get("id")):
                    self.ga_by_city[_s(c.get("id"))] = ga
            moves = ((snap.movements or {}) if isinstance(snap.movements, dict) else {}).get("movement_details") or []
            self.movements[str(snap.game_account_id)] = [m for m in moves if isinstance(m, dict)]
            for m in moves:
                if not isinstance(m, dict):
                    continue
                for side in ("origin", "target"):
                    p = m.get(side) or {}
                    if isinstance(p, dict) and _s(p.get("cityId")) and _s(p.get("avatarId")):
                        self.owner_by_city.setdefault(_s(p.get("cityId")), _s(p.get("avatarId")))

    def city_owner(self, city_id: str) -> str:
        ga = self.ga_by_city.get(city_id)
        if ga is not None and _s(ga.lobby_account_id):
            return _s(ga.lobby_account_id)
        from apps.worldintel.models import WorldDumpCity
        row = (WorldDumpCity._base_manager
               .filter(game_city_id=city_id, dump__game_account__server_id=self.server_id)
               .exclude(owner_id="")
               .order_by("-dump__created_at")
               .values_list("owner_id", flat=True).first())
        return _s(row) or self.owner_by_city.get(city_id, "")


def _lobby_partners(ga, world: _World) -> list:
    node = ga.account.node_id
    return [g for g in world.gas.values()
            if g.pk != ga.pk and g.active and (g.account_id == ga.account_id or g.account.node_id == node)]


def _partners(ga, world: _World) -> list:
    """Same lobby/node + agreement read from the game + same proxy or exit IP.
    An outside partner (not in the hub) counts only by Player-ID, for step 1."""
    from apps.diplomacy import sharing

    partners = list(_lobby_partners(ga, world))
    seen = {str(g.pk) for g in partners}

    def add(g, signal):
        if g is not None and g.pk != ga.pk and g.active and str(g.pk) not in seen:
            g.share_signal = signal
            partners.append(g)
            seen.add(str(g.pk))

    by_name = {g.name.casefold(): g for g in world.gas.values() if g.name}
    outsiders = []
    snap = sharing.observation(ga)
    if sharing.fresh(snap):
        for p in snap.peers or []:
            if p.get("state") != "active":
                continue
            g = by_name.get(_s(p.get("name")).casefold()) or world.ga_by_player.get(_s(p.get("player_id")))
            if g is not None:
                add(g, "agreement")
            elif _s(p.get("player_id")):
                outsiders.append(SimpleNamespace(
                    pk=None, name=_s(p.get("name")) or "ID " + _s(p.get("player_id")),
                    lobby_account_id=_s(p.get("player_id")), account_id=None, active=True,
                    share_signal="agreement_outside"))
    my_name = (ga.name or "").casefold()
    for g in world.gas.values():
        if g.pk == ga.pk or str(g.pk) in seen:
            continue
        other = sharing.observation(g)
        if sharing.fresh(other) and any(p.get("state") == "active" and (
                _s(p.get("name")).casefold() == my_name or _s(p.get("player_id")) == _s(ga.lobby_account_id))
                for p in other.peers or []):
            add(g, "agreement")
    ip = sharing.effective_ip(ga)
    proxies = sharing.proxy_keys(ga)
    for g in world.gas.values():
        if g.pk == ga.pk or str(g.pk) in seen:
            continue
        if ip and sharing.effective_ip(g) == ip:
            add(g, "exit_ip")
        elif proxies and (sharing.proxy_keys(g) & proxies):
            add(g, "proxy")
    return partners + outsiders


SIGNAL_TEXT = {
    "agreement": "acordo de Partilha de IP",
    "agreement_outside": "acordo de Partilha de IP com jogador externo",
    "exit_ip": "mesmo IP de saída",
    "proxy": "mesmo proxy",
}


def _counterpart(job, world: _World):
    """("player", player_id) | ("unknown", city_id) | None."""
    inputs = _inputs(job)
    for key in SUBACCOUNT_ACTIONS.get(job.action_code, ()):
        g = world.gas.get(_s(inputs.get(key)))
        if g is not None and _s(g.lobby_account_id):
            return ("player", _s(g.lobby_account_id))
    if job.action_code == 807:
        for offer in inputs.get("offers") or []:
            if isinstance(offer, dict):
                g = world.gas.get(_s(offer.get("producer_ga_id")))
                if g is not None and _s(g.lobby_account_id):
                    return ("player", _s(g.lobby_account_id))
    for key in PLAYER_ACTIONS.get(job.action_code, ()):
        if _s(inputs.get(key)):
            return ("player", _s(inputs.get(key)))
    for key in CITY_ACTIONS.get(job.action_code, ()):
        city_id = _s(inputs.get(key))
        if city_id:
            owner = world.city_owner(city_id)
            return ("player", owner) if owner else ("unknown", city_id)
    return None


def _goods_keys(job) -> set:
    inputs = _inputs(job)
    keys = set()
    if job.action_code in (8, 811, 801, 802) and _s(inputs.get("resource_idx")):
        keys.add("resource:" + _s(inputs.get("resource_idx")))
    if job.action_code == 804 and _s(inputs.get("unit_id")):
        keys.add("unit:" + _s(inputs.get("unit_id")))
    if job.action_code == 807:
        for offer in inputs.get("offers") or []:
            if isinstance(offer, dict) and _s(offer.get("unit_id")):
                keys.add("unit:" + _s(offer.get("unit_id")))
    return keys


def _player_label(world: _World, player_id: str) -> str:
    g = world.ga_by_player.get(player_id)
    return "%s (ID %s)" % (g.name, player_id) if g is not None else "ID %s" % player_id


def block_reason(job) -> str:
    """The reason, or "" when the job may run."""
    if job.action_code not in GUARDED_ACTIONS or not job.game_account_id:
        return ""
    ga = job.game_account
    if not ga or not ga.server_id:
        return ""
    world = _World(ga.server_id)
    partners = _partners(ga, world)
    if not partners:
        return ""
    partner_players = {_s(p.lobby_account_id): p for p in partners if _s(p.lobby_account_id)}

    cp = _counterpart(job, world)
    if cp is None:
        return ""
    kind, value = cp
    if kind == "unknown":
        return ("Bloqueado (Partilha de IP): dono da cidade %s desconhecido. Rode o dump da ilha "
                "(world dump) e repita a ação %s." % (value, job.action_code))
    y = value
    if y == _s(ga.lobby_account_id):
        return ""

    # Step 1: the counterpart is a partner
    if y in partner_players:
        target = partner_players[y]
        signal = getattr(target, "share_signal", "")
        reason = SIGNAL_TEXT.get(signal) or ("mesmo lobby" if target.account_id == ga.account_id else "mesmo nó")
        return ("Bloqueado (Partilha de IP): contraparte %s é parceira de %s "
                "(mesmo mundo %s, %s). Ação %s cancelada."
                % (target.name, ga.name, ga.server_id, reason, job.action_code))

    from apps.jobs.models import Job

    partner_ids = [p.pk for p in partners if p.pk]
    y_label = _player_label(world, y)

    # Step 2a: triangulation - partners' active jobs with Y
    for other in (Job._base_manager.filter(game_account_id__in=partner_ids, status__in=ACTIVE,
                                           action_code__in=list(GUARDED_ACTIONS))
                  .exclude(pk=job.pk).select_related("game_account")):
        cp2 = _counterpart(other, world)
        if cp2 and cp2[0] == "player" and cp2[1] == y:
            return ("Bloqueado (Partilha de IP / triangulação): %s (parceira de %s) tem a ação %s "
                    "com %s em andamento (%s). Repita depois que terminar."
                    % (other.game_account.name, ga.name, other.action_code, y_label, other.status))

    # Step 2a: triangulation - partners' ships moving from/to Y
    now = time.time()
    for p in partners:
        for m in world.movements.get(str(p.pk), []):
            try:
                arrival = float(m.get("event_time") or 0)
            except (TypeError, ValueError):
                arrival = 0
            if arrival and arrival <= now:
                continue
            ids = {_s((m.get(side) or {}).get("avatarId")) for side in ("origin", "target") if isinstance(m.get(side), dict)}
            if y in ids:
                return ("Bloqueado (Partilha de IP / triangulação): %s (parceira de %s) tem navios "
                        "em movimento com %s (%s). Repita depois que chegarem."
                        % (p.name, ga.name, y_label, m.get("mission_text") or m.get("mission") or "movimento"))

    # Step 2b: resale of the same goods through Y in the last RESALE_DAYS days
    keys = _goods_keys(job)
    if keys:
        since = timezone.now() - timedelta(days=RESALE_DAYS)
        for other in (Job._base_manager.filter(game_account_id__in=partner_ids, status="finished",
                                               finished_at__gte=since,
                                               action_code__in=[8, 811, 801, 802, 804, 807])
                      .select_related("game_account")):
            if not (keys & _goods_keys(other)):
                continue
            cp2 = _counterpart(other, world)
            if cp2 and cp2[0] == "player" and cp2[1] == y:
                free_at = other.finished_at + timedelta(days=RESALE_DAYS)
                return ("Bloqueado (Partilha de IP / revenda via terceiro): %s (parceira de %s) negociou "
                        "o mesmo bem com %s em %s (ação %s). Liberado a partir de %s."
                        % (other.game_account.name, ga.name, y_label,
                           timezone.localtime(other.finished_at).strftime("%d/%m %H:%M"), other.action_code,
                           timezone.localtime(free_at).strftime("%d/%m %H:%M")))
    return ""


def cancel_if_blocked(job) -> bool:
    """Cancel ``job`` when it breaks the rule; True when it was cancelled. Never blocks on an error."""
    try:
        if job.status not in ("queued", "scheduled"):
            return False
        reason = block_reason(job)
        if not reason:
            return False
        from apps.jobs.models import JobLog
        JobLog.objects.create(job=job, level="warn", message=reason)
        job.status = "cancelled"
        job.finished_at = timezone.now()
        job.lease_expires_at = None
        job.save(update_fields=["status", "finished_at", "lease_expires_at", "updated_at"])
        logger.warning(reason)
        return True
    except Exception:  # noqa: BLE001 - the queue never stalls because of the guard
        logger.exception("Trade guard: could not check job %s", getattr(job, "pk", "?"))
        return False
