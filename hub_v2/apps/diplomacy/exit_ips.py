"""N-297: the history of the addresses each game account left through, and the crossings between owners.

Where the records come from:
- automation: the agent measures the exit when a game session goes through a proxy it has not measured lately, and
  reports every account that used it (each job counts as one use);
- manual: the manual control sessions (the agent measures the exit when it opens one);
- ip_sharing: each reading of the game's IP sharing screen.

A crossing is two game accounts of different lobby accounts (different players for the game) on the same address,
at the same time or not. It counts (red, Telegram) when both play the same world and the game's IP sharing screen
shows no agreement between them; on different worlds, or with an agreement, it is only shown.
"""
from __future__ import annotations

import ipaddress
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# the same account back on the same address after this long starts a new stretch
GAP = timedelta(hours=6)


def clean_ip(raw) -> str:
    try:
        return str(ipaddress.ip_address(str(raw or "").strip()))
    except ValueError:
        return ""


def mask(ip: str) -> str:
    """"•••.•••.•••.118" — enough to tell addresses apart, never the address itself."""
    ip = str(ip or "")
    if ":" in ip:
        return "••••:" + ip.rstrip(":").split(":")[-1]
    parts = ip.split(".")
    return "•••.•••.•••." + parts[-1] if len(parts) == 4 else ip


def proxy_label(fingerprint: str) -> str:
    """"P232" for a proxy of the hub's list, from the fingerprint the agent sends (its address never travels)."""
    if not fingerprint:
        return ""
    from apps.manual_control.services import proxy_fingerprint
    from apps.proxy.models import ProxyProfile

    for proxy in ProxyProfile._base_manager.only("id", "address", "port"):
        if proxy_fingerprint(proxy.address, proxy.port) == fingerprint:
            return f"P{proxy.pk}"
    return ""


def record(game_account, ip, *, origin, first_seen, last_seen=None, uses=1, label="", node=None, tell=True):
    """Keep one use (or a batch of uses) of an address; returns the record, or None for an unusable address."""
    from .models import ExitIPRecord

    ip = clean_ip(ip)
    if not ip or game_account is None:
        return None
    last_seen = max(last_seen or first_seen, first_seen)
    with transaction.atomic():
        current = (ExitIPRecord._base_manager.select_for_update()
                   .filter(game_account=game_account, ip=ip, origin=origin, last_seen__gte=first_seen - GAP,
                           first_seen__lte=last_seen + GAP)
                   .order_by("-last_seen").first())
        if current:
            current.first_seen = min(current.first_seen, first_seen)
            current.last_seen = max(current.last_seen, last_seen)
            current.uses += max(0, int(uses or 0))
            current.proxy_label = label or current.proxy_label
            current.node = node or current.node
            current.save(update_fields=["first_seen", "last_seen", "uses", "proxy_label", "node", "updated_at"])
        else:
            current = ExitIPRecord._base_manager.create(
                game_account=game_account, account_id=game_account.account_id, node=node, ip=ip, origin=origin,
                first_seen=first_seen, last_seen=last_seen, uses=max(1, int(uses or 1)), proxy_label=label or "",
            )
    cross(current, tell=tell)
    return current


def cross(rec, tell: bool = True) -> list:
    """Find the other owners' accounts on the same address and keep (or widen) the crossing; tells the new ones."""
    from .models import ExitIPCrossing, ExitIPRecord

    found = []
    # only within the organization: another customer's accounts are never named here
    others = (ExitIPRecord._base_manager.filter(ip=rec.ip, account__organization_id=rec.account.organization_id)
              .exclude(account_id=rec.account_id).select_related("game_account"))
    for other in others:
        a, b = sorted([rec.game_account, other.game_account], key=lambda ga: str(ga.pk))
        overlap = other.first_seen <= rec.last_seen and other.last_seen >= rec.first_seen
        first_at, last_at = min(rec.first_seen, other.first_seen), max(rec.last_seen, other.last_seen)
        together = (max(rec.first_seen, other.first_seen), min(rec.last_seen, other.last_seen)) if overlap else (None, None)
        with transaction.atomic():
            crossing, created = ExitIPCrossing._base_manager.select_for_update().get_or_create(
                ip=rec.ip, game_account_a=a, game_account_b=b,
                defaults={"first_at": first_at, "last_at": last_at, "simultaneous": overlap,
                          "together_from": together[0], "together_to": together[1]},
            )
            if not created:
                crossing.first_at = min(crossing.first_at, first_at)
                crossing.last_at = max(crossing.last_at, last_at)
                if overlap:
                    crossing.simultaneous = True
                    crossing.together_from = min(filter(None, [crossing.together_from, together[0]]))
                    crossing.together_to = max(filter(None, [crossing.together_to, together[1]]))
                crossing.save()
        if created and tell:
            _tell(crossing)
        found.append(crossing)
    return found


def same_world(crossing) -> bool:
    """The game's rules on sharing an address are per world: accounts on different worlds are only shown."""
    return crossing.game_account_a.server_id == crossing.game_account_b.server_id


def has_agreement(crossing) -> bool:
    """The game's IP sharing screen (of either side) shows an active agreement between both players."""
    from .sharing import peer_of

    try:
        for one, other in ((crossing.game_account_a, crossing.game_account_b),
                           (crossing.game_account_b, crossing.game_account_a)):
            peer = peer_of(one, other)
            if peer and peer.get("state") == "active":
                return True
    except Exception:  # noqa: BLE001 - an unreadable agreement is no agreement
        logger.warning("Could not read the IP sharing agreement of crossing %s", crossing.pk, exc_info=True)
    return False


def _tell(crossing) -> None:
    if not same_world(crossing) or has_agreement(crossing):
        return
    try:
        from apps.telegram.services.notifications import notify

        a, b = crossing.game_account_a, crossing.game_account_b
        local = timezone.localtime
        when = (f"ao mesmo tempo: {local(crossing.together_from):%d/%m %H:%M} → {local(crossing.together_to):%d/%m %H:%M}"
                if crossing.simultaneous else
                f"em horários diferentes: {local(crossing.first_at):%d/%m %H:%M} → {local(crossing.last_at):%d/%m %H:%M}")
        sent = notify(event_key="ip_crossing", game_account=a, title="Mesmo IP em contas de donos diferentes",
                      body=f"{a.name} e {b.name}", pair=f"{a.name} ({a.server_id}) e {b.name} ({b.server_id})",
                      when=when, address=mask(crossing.ip))
        if sent:
            type(crossing)._base_manager.filter(pk=crossing.pk).update(notified_at=timezone.now())
    except Exception:  # noqa: BLE001 - telling about it must not lose the record
        logger.warning("Could not tell about IP crossing %s", crossing.pk, exc_info=True)


# --- the sources -------------------------------------------------------------------------------------------------

def from_manual(session, uses: int = 1, tell: bool = True) -> None:
    """A manual control session that measured its exit (uses=0 when only its end widens the stretch)."""
    from .models import ExitIPRecord

    start = session.activated_at or session.created_at
    if not session.exit_ip or not start:
        return
    end = session.ended_at or session.last_request_at or start
    record(session.game_account, session.exit_ip, origin=ExitIPRecord.MANUAL, first_seen=start, last_seen=end,
           uses=uses, label=session.proxy_label, node=session.node, tell=tell)


def from_sharing(snapshot, tell: bool = True) -> None:
    """A reading of the game's IP sharing screen."""
    from apps.accounts.models import Node

    from .models import ExitIPRecord

    if not snapshot.exit_ip:
        return
    node = Node._base_manager.filter(pk=snapshot.source_node_id).first()
    record(snapshot.game_account, snapshot.exit_ip, origin=ExitIPRecord.IP_SHARING, first_seen=snapshot.checked_at,
           label=proxy_label(snapshot.proxy_fingerprint), node=node, tell=tell)


def backfill() -> dict:
    """Bring in what the hub already knew before N-297: the manual control sessions and the IP sharing readings."""
    from apps.manual_control.models import ManualControlSession

    from .models import IPSharingSnapshot

    counts = {"manual": 0, "ip_sharing": 0}
    for session in (ManualControlSession._base_manager.exclude(exit_ip="").select_related("game_account", "node")
                    .order_by("created_at")):
        from_manual(session, tell=False)          # the past is shown, not announced
        counts["manual"] += 1
    for snapshot in IPSharingSnapshot._base_manager.exclude(exit_ip=None).select_related("game_account"):
        from_sharing(snapshot, tell=False)
        counts["ip_sharing"] += 1
    return counts


def open_alerts() -> int:
    """Recent crossings that count (same world, no agreement) nobody marked as seen yet."""
    from .models import ExitIPCrossing

    rows = ExitIPCrossing.objects.filter(acknowledged_at=None, last_at__gte=timezone.now() - RECENT).select_related("game_account_a", "game_account_b")
    return sum(1 for crossing in rows if same_world(crossing) and not has_agreement(crossing))


# --- by where each lobby leaves now (N-391: Proxies and Partilha de IP read it from here) ---------------------------

IN_USE = timedelta(days=1)          # "em uso" = a character of the lobby really left through it in this time
RECENT = timedelta(days=7)          # detours shown on the lobby; and two owners on one address are a problem of today


def exits_by_lobby(account_ids=None, now=None) -> dict:
    """{account pk: {"now": {...} or None, "detours": [...]}}, from the addresses really measured, whatever is reserved.

    "now": the last exit within a day. "detours": the other proxies the lobby left through in the last week (its own
    failed and the agent's took over, or the hub changed it), each with when it was last seen."""
    from .models import ExitIPRecord

    now = now or timezone.now()
    records = ExitIPRecord._base_manager.filter(last_seen__gte=now - RECENT)
    if account_ids is not None:
        records = records.filter(account_id__in=list(account_ids))
    seen: dict = {}
    for account_id, name, label, ip, first, last in records.order_by("last_seen").values_list(
            "account_id", "game_account__name", "proxy_label", "ip", "first_seen", "last_seen"):
        slot = seen.setdefault(account_id, {}).setdefault(ip, {"label": "", "raw_ip": ip, "names": set(), "since": first, "at": last})
        slot["label"], slot["at"], slot["since"] = label or slot["label"] or "direto", last, min(first, slot["since"])
        if last >= now - IN_USE:
            slot["names"].add(name)
    out = {}
    for account_id, by_ip in seen.items():
        rows = sorted(by_ip.values(), key=lambda s: s["at"], reverse=True)
        current = rows[0] if rows[0]["at"] >= now - IN_USE else None
        for row in rows:                     # it came back to the one in use: a detour; otherwise the one before it
            row["back"] = bool(current) and row["since"] > current["since"]
        out[account_id] = {"now": current, "detours": rows[1:] if current else rows}
    return out


# --- the page ----------------------------------------------------------------------------------------------------

PERIODS = {"7": 7, "30": 30, "90": 90, "all": None}
PALETTE = ["#4f86b9", "#8b5e34", "#0f766e", "#b7893a", "#be185d", "#7c3aed", "#15803d", "#c2410c", "#0369a1", "#a16207",
           "#9333ea", "#0e7490", "#b45309", "#4d7c0f", "#be123c", "#1d4ed8"]


def history_context(*, period="30", server="", lobby="", full=False, now=None) -> dict:
    """Everything the History page draws, already scoped to the organization of the request."""
    from apps.accounts.models import Account, GameAccount

    from .models import ExitIPCrossing, ExitIPRecord

    now = now or timezone.now()
    period = period if period in PERIODS else "30"
    days = PERIODS[period]
    records = ExitIPRecord.objects.select_related("game_account", "account", "node")
    crossings = ExitIPCrossing.objects.select_related("game_account_a__account", "game_account_b__account")
    if server:
        records = records.filter(game_account__server_id=server)
        crossings = crossings.filter(game_account_a__server_id=server)
    if lobby:
        records = records.filter(account_id=lobby)
    first = records.order_by("first_seen").values_list("first_seen", flat=True).first()
    start = now - timedelta(days=days) if days else (first or now - timedelta(days=30))
    if days:
        records = records.filter(last_seen__gte=start)
        crossings = crossings.filter(last_at__gte=start)
    records = list(records.order_by("first_seen"))
    span = max((now - start).total_seconds(), 1)

    colors: dict[str, str] = {}
    for rec in sorted(records, key=lambda r: r.first_seen):
        colors.setdefault(rec.ip, PALETTE[len(colors) % len(PALETTE)])

    def show(ip):
        return ip if full else mask(ip)

    cross_rows = []
    crossed_ips: set[tuple[str, str]] = set()
    for crossing in crossings:
        agreed = has_agreement(crossing)
        world = same_world(crossing)
        if not agreed and world:
            crossed_ips.add((str(crossing.game_account_a_id), crossing.ip))
            crossed_ips.add((str(crossing.game_account_b_id), crossing.ip))
        label = next((r.proxy_label for r in records if r.ip == crossing.ip and r.proxy_label), "")
        cross_rows.append({"obj": crossing, "ip": show(crossing.ip), "label": label, "agreed": agreed, "same_world": world,
                           "risk": world and not agreed,
                           "color": colors.get(crossing.ip, "#7c3aed"),
                           "origins": sorted({r.get_origin_display() for r in records if r.ip == crossing.ip})})
        cross_rows[-1]["recent"] = crossing.last_at >= now - RECENT
    alerts = [row for row in cross_rows if row["risk"] and row["recent"] and not row["obj"].acknowledged_at]

    # the timeline: lobby -> game account -> its stretches on the time axis
    lobbies: dict = {}
    for rec in records:
        lob = lobbies.setdefault(rec.account_id, {"account": rec.account, "nodes": set(), "rows": {}})
        if rec.node:
            lob["nodes"].add(rec.node.name)
        row = lob["rows"].setdefault(rec.game_account_id, {"ga": rec.game_account, "segments": [], "now": None})
        left = max(0.0, (rec.first_seen - start).total_seconds() / span * 100)
        right = min(100.0, (rec.last_seen - start).total_seconds() / span * 100)
        row["segments"].append({
            "left": round(min(left, 98.8), 2), "width": round(max(right - left, 1.2), 2), "color": colors[rec.ip],
            "label": rec.proxy_label or "direto", "manual": rec.origin == ExitIPRecord.MANUAL,
            "cross": (str(rec.game_account_id), rec.ip) in crossed_ips,
            "title": f"{rec.proxy_label or 'sem proxy da lista'} · {show(rec.ip)} · "
                     f"{timezone.localtime(rec.first_seen):%d/%m %H:%M} → {timezone.localtime(rec.last_seen):%d/%m %H:%M}"
                     f" · {rec.get_origin_display().lower()}",
        })
        if row["now"] is None or rec.last_seen >= row["now"]["at"]:
            row["now"] = {"at": rec.last_seen, "label": rec.proxy_label or "direto", "ip": show(rec.ip)}
    timeline = [{"account": lob["account"], "nodes": sorted(lob["nodes"]),
                 "rows": sorted(lob["rows"].values(), key=lambda r: r["ga"].name.lower())}
                for lob in sorted(lobbies.values(), key=lambda l: str(l["account"].label or l["account"].email).lower())]

    # what changed: an account moving to another address or node, in the order it happened
    changes = []
    by_ga: dict = {}
    for rec in sorted((r for r in records if r.origin == ExitIPRecord.AUTOMATION), key=lambda r: r.first_seen):
        prev = by_ga.get(rec.game_account_id)
        if prev and prev.ip != rec.ip and prev.last_seen > rec.last_seen:
            # N-391: it came back to the same proxy: a detour, not a change
            changes.append({"at": rec.first_seen, "kind": "detour", "ga": rec.game_account,
                            "text": f"{prev.proxy_label or 'direto'} → {rec.proxy_label or 'direto'} → {prev.proxy_label or 'direto'}"})
            continue
        if prev and prev.ip != rec.ip:
            changes.append({"at": rec.first_seen, "kind": "ip", "ga": rec.game_account,
                            "text": f"{prev.proxy_label or 'direto'} → {rec.proxy_label or 'direto'}"})
        if prev and prev.node_id and rec.node_id and prev.node_id != rec.node_id:
            changes.append({"at": rec.first_seen, "kind": "node", "ga": rec.game_account,
                            "text": f"{prev.node.name} → {rec.node.name}"})
        by_ga[rec.game_account_id] = rec
    for row in cross_rows:
        if row["risk"]:
            changes.append({"at": row["obj"].first_at if not row["obj"].simultaneous else row["obj"].together_from,
                            "kind": "cross" if row["recent"] else "past", "ga": row["obj"].game_account_a,
                            "text": f"{row['obj'].game_account_a.name} · {row['obj'].game_account_b.name} no mesmo IP"})
    changes.sort(key=lambda c: c["at"], reverse=True)

    # by where each lobby leaves now, the same reading the Proxies page shows
    lobby_exits = []
    chosen = Account.objects.filter(pk=lobby) if lobby else Account.objects.all()
    exits = exits_by_lobby([a.pk for a in chosen], now)
    for account in chosen.order_by("label", "email"):
        item = exits.get(account.pk) or {"now": None, "detours": []}
        if not item["now"] and not item["detours"]:
            continue
        for slot in ([item["now"]] if item["now"] else []) + item["detours"]:
            slot["ip"], slot["names"] = show(slot["raw_ip"]), sorted(slot["names"], key=str.lower)
        lobby_exits.append({"account": account, **item})
    leaving = [item for item in lobby_exits if item["now"]]
    past = [row for row in cross_rows if row["risk"] and not row["recent"]]

    latest = max(records, key=lambda r: r.last_seen, default=None)
    axis = [{"left": round(i * 25, 2), "text": timezone.localtime(start + (now - start) * i / 4).strftime("%d/%m")}
            for i in range(5)]
    return {
        "period": period, "server": server, "lobby": str(lobby or ""), "full": full,
        "periods": [("7", "7 dias"), ("30", "30 dias"), ("90", "90 dias"), ("all", "Tudo")],
        "servers": sorted(set(GameAccount.objects.filter(active=True).values_list("server_id", flat=True))),
        "lobbies": Account.objects.order_by("label", "email"),
        "start": start, "now": now, "axis": axis,
        "crossings": cross_rows, "alerts": alerts,
        "alert_count": len([r for r in cross_rows if r["risk"] and r["recent"]]), "past_count": len(past),
        "timeline": timeline, "changes": changes[:30], "lobby_exits": lobby_exits,
        "ips_now": len({item["now"]["raw_ip"] for item in leaving}), "lobbies_now": len(leaving),
        "accounts_now": len({(item["account"].pk, name) for item in leaving for name in item["now"]["names"]}),
        "changes_count": len([c for c in changes if c["kind"] in ("ip", "node")]),
        "detours_count": len([c for c in changes if c["kind"] == "detour"]),
        "latest": latest,
        "records": [{"rec": r, "ip": show(r.ip), "color": colors[r.ip],
                     "cross": (str(r.game_account_id), r.ip) in crossed_ips}
                    for r in sorted(records, key=lambda r: r.last_seen, reverse=True)[:200]],
        "record_count": len(records),
    }
