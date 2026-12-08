"""Accounts panel extras: transports in progress, and the IP-sharing + friends bar.

Display only:
- transports: AccountSnapshot.movements["movement_details"], kept by action 13 (ship movements);
- IP sharing: the hub's own data (apps.diplomacy.sharing, action 32);
- friends: the "FRIENDS_LIST {json}" line of each subaccount's last action 40 job.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone as dt_timezone

from django import template
from django.utils import timezone

register = template.Library()

SHIPS = {
    "transport": "Mercante",
    "freighter": "Cargueiro",
}

RESOURCES = {
    "wood": "Madeira",
    "wine": "Vinho",
    "marble": "Mármore",
    "glass": "Cristal",
    "crystal": "Cristal",
    "sulfur": "Enxofre",
}

FRIENDS_MARKER = "FRIENDS_LIST "
FRIENDS_MIN_AGENT_VERSION = (0, 6, 1)   # first agent with action 40
FRIENDS_MAX_AGE_DAYS = 30                # older readings show as "no reading"


def _int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@register.filter
def transports_in_progress(game_account) -> dict:
    """{"items": [...], "read_ago": seconds since the reading, or None}."""
    snap = getattr(game_account, "snapshot", None)
    data = (getattr(snap, "movements", None) or {}) if snap else {}
    if not isinstance(data, dict):
        data = {}
    now = int(time.time())
    captured = _int(data.get("captured_at"))
    items = []
    for mov in data.get("movement_details") or []:
        if not isinstance(mov, dict) or not mov.get("is_own"):
            continue
        cargo = {str(k): _int(v) for k, v in (mov.get("cargo") or {}).items() if _int(v) > 0}
        if not cargo:
            continue
        arrival = _int(mov.get("event_time"))
        if arrival and arrival <= now:
            continue
        fleet = {str(k): _int(v) for k, v in (mov.get("fleet") or {}).items() if _int(v) > 0}
        ships = sum(fleet.values())
        text = str(mov.get("mission_text") or "")
        if "(" in text and text.endswith(")"):
            stage = text[text.rfind("(") + 1:-1]
        elif mov.get("is_returning"):
            stage = "Voltando"
        else:
            stage = "Em viagem"
        items.append({
            "origin": str((mov.get("origin") or {}).get("name") or "?"),
            "target": str((mov.get("target") or {}).get("name") or "?"),
            "mission": text,
            "returning": bool(mov.get("is_returning")),
            "cargo": [{"name": RESOURCES.get(k, k), "amount": q} for k, q in cargo.items()],
            "total": sum(cargo.values()),
            "ships": ships,
            "ship_types": ", ".join("%s %d" % (SHIPS.get(k, k), q) for k, q in fleet.items()),
            "per_ship": (sum(cargo.values()) // ships) if ships else None,
            "stage": stage,
            "left": (arrival - now) if arrival else None,
        })
    items.sort(key=lambda i: i["left"] if i["left"] is not None else 10**9)
    return {"items": items, "read_ago": (now - captured) if captured else None}


def _local(epoch: int) -> str:
    """The time in the user's time zone: HH:MM today, dd/mm HH:MM before."""
    if not epoch:
        return ""
    when = timezone.localtime(datetime.fromtimestamp(epoch, dt_timezone.utc))
    today = timezone.localtime().date()
    return when.strftime("%H:%M") if when.date() == today else when.strftime("%d/%m %H:%M")


def _ago(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return "há %d min" % (seconds // 60)
    if seconds < 48 * 3600:
        return "há %d h" % (seconds // 3600)
    return "há %d dias" % (seconds // 86400)


@register.simple_tag
def sharing_and_friends(account_cards):
    from apps.diplomacy import sharing
    from apps.jobs.models import Job, JobLog

    gas = {}
    for card in account_cards or []:
        ga = card.get("game_account") if isinstance(card, dict) else getattr(card, "game_account", None)
        if ga is not None and getattr(ga, "server_id", ""):
            gas[str(ga.pk)] = ga
    if not gas:
        return {}
    now = int(time.time())

    # ── IP sharing (the hub's own data) ──
    rows = sharing.pairs(list(sharing.accounts().filter(pk__in=list(gas))))
    worlds, partners = {}, {}
    count = {"active": 0, "pending": 0, "attention": 0, "unknown": 0}
    for r in rows:
        a, b = r["a"], r["b"]
        count[r["category"]] = count.get(r["category"], 0) + 1
        worlds.setdefault(r["server_id"], []).append({
            "a": a.name, "b": b.name, "outside": getattr(b, "pk", None) is None,
            "category": r["category"], "label": r["label"], "evidence": r["evidence"],
            "checked": _local(int(r["checked_at"].timestamp())) if r.get("checked_at") else "",
        })
        if r["state"] == "active":
            for x, y in ((a, b), (b, a)):
                if getattr(x, "pk", None):
                    target = partners.setdefault(str(x.pk), {"ids": set(), "names": set()})
                    pid = str(getattr(y, "lobby_account_id", "") or getattr(y, "player_id", "") or "")
                    if pid:
                        target["ids"].add(pid)
                    target["names"].add((y.name or "").casefold())

    # ── Friends (action 40) ──
    ours = {}
    for ga in gas.values():
        if ga.lobby_account_id:
            ours.setdefault(ga.server_id, {})[str(ga.lobby_account_id)] = ga.name
    last, last_ok = {}, {}
    since = timezone.now() - timedelta(days=FRIENDS_MAX_AGE_DAYS)
    for j in (Job.objects.filter(game_account_id__in=list(gas), action_code=40, created_at__gte=since,
                                 status__in=("finished", "error", "cancelled"))
              .order_by("-created_at").only("id", "game_account_id", "status", "created_at").iterator()):
        k = str(j.game_account_id)
        last.setdefault(k, j)
        if j.status == "finished":
            last_ok.setdefault(k, j)
            if len(last_ok) == len(gas):
                break  # the last good reading of every account is in hand
    running = {str(x) for x in Job.objects.filter(game_account_id__in=list(gas), action_code=40,
                                                  status__in=("queued", "scheduled", "running"))
               .values_list("game_account_id", flat=True)}
    readings = {}
    ok_ids = {j.pk: k for k, j in last_ok.items()}
    for job_id, msg in (JobLog.objects.filter(job_id__in=list(ok_ids), message__startswith=FRIENDS_MARKER)
                        .values_list("job_id", "message")):
        try:
            readings[ok_ids[job_id]] = json.loads(msg[len(FRIENDS_MARKER):])
        except ValueError:
            pass

    accounts, total_online, total_friends = [], 0, 0
    for k, ga in sorted(gas.items(), key=lambda x: (x[1].server_id, (x[1].name or "").casefold())):
        node = ga.account.node
        data = readings.get(k) or {}
        p = partners.get(k, {"ids": set(), "names": set()})
        friends = []
        for f in data.get("friends") or []:
            fid, name = str(f.get("id") or ""), str(f.get("name") or "")
            click = int(f.get("last_click") or 0)
            friends.append({
                "id": fid, "name": name, "state": int(f.get("state") or 0),
                "click": _local(click), "click_ago": _ago(now - click) if click else "",
                "vacation": bool(f.get("vacation")), "inactive": bool(f.get("inactive")),
                "banned": bool(f.get("banned")), "ally": f.get("ally") or "",
                "ours": fid in ours.get(ga.server_id, {}),
                "sharing": fid in p["ids"] or name.casefold() in p["names"],
            })
        online = sum(1 for f in friends if f["state"] == 1)
        total_online += online
        total_friends += len(friends)
        read_at = int(data.get("server_time") or 0)
        latest = last.get(k)
        accounts.append({
            "game_account_id": k, "name": ga.name, "world": ga.server_id,
            "has_action": bool(node and sharing.version_at_least(node, FRIENDS_MIN_AGENT_VERSION)),
            "node": node.name if node else "",
            "updating": k in running,
            "read": _local(read_at), "read_ago": _ago(now - read_at) if read_at else "",
            "has_reading": k in last_ok,
            "failed": bool(latest and latest.status != "finished"),
            "friends": friends, "online": online,
        })

    return {
        "worlds": [{"world": w, "pairs": v} for w, v in sorted(worlds.items())],
        "pairs_total": len(rows), "pairs_active": count.get("active", 0),
        "pairs_pending": count.get("pending", 0), "pairs_attention": count.get("attention", 0),
        "accounts": accounts, "online": total_online, "friends": total_friends,
    }
