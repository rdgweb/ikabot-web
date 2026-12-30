"""N-298: everything /proxy/ draws. The platform's page sees every organization's proxies."""
from __future__ import annotations

from urllib.parse import quote

from collections import defaultdict
from datetime import timedelta

from django.utils import timezone

TABS = [("all", "Todos"), ("free", "Livres"), ("used", "Em uso"), ("reserve", "Reserva"), ("parked", "Parados"),
        ("rotated", "Trocados"), ("multi", "Vários lobbies"), ("gone", "Fora da lista")]
COLORS = ["#4f86b9", "#8b5e34", "#0f766e", "#b7893a", "#be185d", "#7c3aed", "#15803d", "#c2410c"]


def _mask(ip: str) -> str:
    from apps.diplomacy.exit_ips import mask

    return mask(ip)


def _merge(periods: list) -> list:
    """Oldest first; stretches with the same address, state and holder become one."""
    merged = []
    for period in sorted(periods, key=lambda p: p.started_at):
        key = (period.address, period.state, period.account_id, period.node_id if not period.account_id else None, period.lent)
        last = merged[-1] if merged else None
        if last is not None and last["key"] == key:
            last["end"] = None if period.ended_at is None or last["end"] is None else max(last["end"], period.ended_at)
            last["imported"] = last["imported"] and period.source == "import"
            continue
        merged.append({"key": key, "address": period.address, "state": period.state, "account_id": period.account_id,
                       "account_label": period.account_label, "node_label": period.node_label, "lent": period.lent,
                       "start": period.started_at, "end": period.ended_at, "imported": period.source == "import"})
    for item in merged:
        if item["end"] is None and any(other["start"] > item["start"] for other in merged if other is not item):
            later = [other["start"] for other in merged if other["start"] > item["start"]]
            item["end"] = min(later)              # an imported stretch never stays open past the next one
    return merged


def _quota(quota: dict) -> dict:
    """N-328: the month's Webshare replacements, with the period's end as a date."""
    from .replacement import _parse

    return {**quota, "until": _parse(quota.get("until"))} if quota else {}


def board_context(*, tab="all", org="", lobby="", world="", people="", full=False, now=None) -> dict:
    from apps.accounts.models import Account
    from apps.diplomacy.models import ExitIPRecord
    from apps.orgs.services import default_organization

    from . import people as people_of
    from .maintenance import last_result, last_run
    from .models import AccountProxyReservation, ProxyPeriod, ProxyProfile

    now = now or timezone.now()
    since = now - timedelta(days=30)
    platform_id = default_organization().pk
    show = (lambda ip: ip) if full else _mask

    proxies = list(ProxyProfile._base_manager.select_related(
        "organization", "assigned_node", "lent_to", "owner_account", "owner_node").order_by("pk"))
    accounts = {a.pk: a for a in Account._base_manager.select_related("organization", "node")}
    characters, treaties = people_of.characters(), people_of.agreements()

    # reservations: 1st, 2nd, 3rd of each lobby; the first one that works is the one in use
    by_account = defaultdict(list)
    for reservation in (AccountProxyReservation._base_manager.select_related("proxy_profile")
                        .order_by("created_at", "proxy_profile__address")):
        by_account[reservation.account_id].append(reservation.proxy_profile)
    slot_of = {}
    for account_id, held in by_account.items():
        in_use = next((p.pk for p in held if p.active and p.last_test_status is True), None)
        for position, proxy in enumerate(held, start=1):
            works = proxy.active and proxy.last_test_status is True
            slot_of[proxy.pk] = {"account_id": account_id, "position": position,
                                 "use": "em uso" if proxy.pk == in_use else ("reserva" if works else "falha")}

    # N-391: "em uso" is where a character really left through in the last day, as Partilha de IP says; being the
    # lobby's reserved one is not enough
    from apps.diplomacy.exit_ips import RECENT, exits_by_lobby

    exits = exits_by_lobby(now=now)
    leaving = {item["now"]["label"] for item in exits.values() if item["now"]}
    for item in exits.values():
        for seen in ([item["now"]] if item["now"] else []) + item["detours"]:
            seen["ip"] = show(seen["raw_ip"])

    # who used what: the proxies' own history and the IP history (N-297)
    periods = defaultdict(list)
    for period in ProxyPeriod._base_manager.all():
        if period.proxy_id:
            periods[period.proxy_id].append(period)
    lobbies_of = defaultdict(set)          # proxy pk -> accounts that used it
    lobbies_at = defaultdict(set)          # address -> accounts that left through it
    spans = defaultdict(lambda: defaultdict(list))   # proxy pk -> account -> [start, end]
    for proxy_id, items in periods.items():
        for period in items:
            if period.account_id and not period.released:
                lobbies_of[proxy_id].add(period.account_id)
                lobbies_at[period.address].add(period.account_id)
                spans[proxy_id][period.account_id].append((period.started_at, period.ended_at or now))
    label_pk = {f"P{p.pk}": p.pk for p in proxies}
    released = {p.proxy_id for items in periods.values() for p in items if p.released}
    for label, account_id, ip, first, last in ExitIPRecord._base_manager.values_list(
            "proxy_label", "account_id", "ip", "first_seen", "last_seen"):
        pk = label_pk.get(label)
        if pk is not None and pk not in released:
            lobbies_of[pk].add(account_id)
            spans[pk][account_id].append((first, last))
        lobbies_at[ip].add(account_id)

    from apps.orgs.models import Organization

    org_names = dict(Organization.objects.values_list("pk", "name"))

    def org_name(organization_id):
        if organization_id == platform_id:
            return "Plataforma"
        return org_names.get(organization_id) or "Cliente"

    def account_label(account_id):
        account = accounts.get(account_id)
        return account.label if account else "conta apagada"

    rows, counts, color_of = [], defaultdict(int), {}
    stock = {"free": 0, "used": 0, "reserve": 0, "parked": 0, "gone": 0, "rotated": 0, "nodes": 0, "lobbies": set()}
    org_choices = {}
    for proxy in proxies:
        history = _merge(periods.get(proxy.pk, []))
        rotations = sum(1 for before, after in zip(history, history[1:])
                        if after["address"] != before["address"] and after["start"] >= since)
        users = lobbies_of[proxy.pk] | lobbies_at.get(proxy.address, set())
        user_orgs = {accounts[a].organization_id for a in users if a in accounts}
        slot = slot_of.get(proxy.pk)
        if not proxy.active:
            kind, situation = "gone", "fora da lista"
        elif f"P{proxy.pk}" in leaving:
            kind, situation = "used", "em uso"
        elif slot:
            kind, situation = "reserve", "falha" if slot["use"] == "falha" else "reserva do lobby"
        elif proxy.assigned_node_id:
            kind, situation = "reserve", "reserva do agente"
        elif proxy.owned_since:
            kind, situation = "parked", "parado"
        else:
            kind, situation = "free", "livre"
        holder_id = slot["account_id"] if slot else proxy.owner_account_id
        if holder_id:
            owner = account_label(holder_id)
        elif proxy.assigned_node_id or proxy.owner_node_id:
            owner = "agente " + (proxy.assigned_node.name if proxy.assigned_node_id else proxy.owner_node.name)
        else:
            owner = ""
        if proxy.lent_to_id:
            org_key, org_label = "lent", f"Emprestado · {org_name(proxy.organization_id)}"
        elif proxy.organization_id == platform_id:
            org_key, org_label = "platform", "Plataforma"
        else:
            org_key, org_label = str(proxy.organization_id), org_name(proxy.organization_id)
            org_choices[org_key] = org_label
        ours = proxy.organization_id == platform_id or proxy.lent_to_id
        if ours or kind in ("used", "reserve"):          # N-391: the same number as the tab below
            stock[kind] += 1
        if kind == "used" and holder_id:
            stock["lobbies"].add(holder_id)
        if ours:
            stock["rotated"] += rotations
            if kind == "reserve" and not slot:
                stock["nodes"] += 1
        tags = set()
        if kind != "gone":
            tags.add(kind)
        else:
            tags.add("gone")
        if rotations:
            tags.add("rotated")
        if len(users) > 1:
            tags.add("multi")
        timeline = []
        for index, item in enumerate(reversed(history)):
            older = history[len(history) - index - 2] if len(history) - index - 2 >= 0 else None
            holder = item["account_label"] or (("agente " + item["node_label"]) if item["node_label"] else "")
            note = []
            if older is not None and older["address"] != item["address"]:
                note.append("troca do provedor")
            if item["imported"]:
                note.append("do Histórico de IP")
            timeline.append({"start": item["start"], "end": item["end"], "address": show(item["address"]),
                             "state": dict(ProxyPeriod.STATES).get(item["state"], item["state"]), "code": item["state"],
                             "holder": holder, "lent": item["lent"], "note": " · ".join(note),
                             "color": color_of.setdefault(item["account_id"], COLORS[len(color_of) % len(COLORS)])
                             if item["account_id"] else "#9ca3af"})
        rows.append({
            "proxy": proxy, "label": f"P{proxy.pk}", "address": show(proxy.address), "kind": kind,
            "situation": situation, "use": slot["use"] if slot else "", "owner": owner, "holder_id": holder_id,
            "org_key": org_key, "org_label": org_label, "tags": tags,
            "lobbies": len(users), "orgs": len(user_orgs), "rotations": rotations,
            "editable": proxy.organization_id == platform_id and not proxy.lent_to_id,
            "releasable": kind == "parked" and proxy.organization_id == platform_id and not proxy.lent_to_id,
            "timeline": timeline[:14], "more": max(0, len(timeline) - 14),
            "spans": {a: (min(s for s, _ in v), max(e for _, e in v)) for a, v in spans[proxy.pk].items()},
            "users": users,
        })

    # filters
    def keep_org(row):
        return not org or row["org_key"] == org

    def keep_lobby(row):
        return not lobby or str(row["holder_id"]) == lobby or lobby in {str(a) for a in row["users"]}

    def keep_people(account_id):
        """N-391: the world and the situation asked for, by the characters of who holds the proxy now."""
        if not world and not people:
            return True
        worlds = [w for w in characters.get(account_id, {}).get("worlds", []) if not world or w["server"] == world]
        on = sum(w["on"] for w in worlds)
        return bool(worlds) and (not people or (on > 0) == (people == "on"))

    scoped = [row for row in rows if keep_org(row) and keep_lobby(row) and keep_people(row["holder_id"])]
    for row in scoped:
        counts["all"] += 1
        for name in row["tags"]:
            counts[name] += 1
    shown = scoped if tab == "all" else [row for row in scoped if tab in row["tags"]]

    # by lobby: the one in use, and the lobby's own that nobody uses (with their place in the replacement line)
    from .replacement import line_up

    result = last_result()
    quota = result.get("webshare_quota") or {}
    line = line_up(quota, now)

    def kept_item(proxy, state):
        queued = line["by_proxy"].get(proxy.pk)
        return {"pk": proxy.pk, "label": f"P{proxy.pk}", "address": show(proxy.address), "state": state,
                "ok": proxy.last_test_status is True, "queued": queued}

    lobby_cards = []
    spans_of = {row["proxy"].pk: row["spans"] for row in rows}
    for account in sorted(accounts.values(), key=lambda a: (a.organization_id != platform_id, a.label.lower())):
        held = by_account.get(account.pk, [])
        parked = [r for r in rows if r["kind"] == "parked" and r["proxy"].owner_account_id == account.pk]
        # a proxy replaced or out of the provider's list is nobody's any more: no "→ hoje de" line for it
        left = [r for r in rows if r["kind"] != "gone" and account.pk in r["users"]
                and r["holder_id"] and r["holder_id"] != account.pk]
        if not (held or parked or left):
            continue
        if (lobby and str(account.pk) != lobby) or not keep_people(account.pk):
            continue
        if org and not any(r["org_key"] == org for r in rows if r["holder_id"] == account.pk or account.pk in r["users"]):
            continue
        using = [p for p in held if slot_of[p.pk]["use"] == "em uso"]
        in_use = [{"label": f"P{p.pk}", "address": show(p.address), "latency": p.last_test_latency_ms,
                   "node": p.assigned_node.name if p.assigned_node_id else "",
                   # N-391: the other lobbies seen on it, the last one first
                   "others": [{"label": account_label(a), "at": end, "now": end >= now - RECENT} for end, a in sorted(
                       ((s[1], a) for a, s in spans_of.get(p.pk, {}).items() if a != account.pk), key=lambda i: i[0], reverse=True)]}
                  for p in using]
        kept = [kept_item(p, "falha" if slot_of[p.pk]["use"] == "falha" else "reserva") for p in held if p not in using]
        kept += [kept_item(r["proxy"], "parado") for r in parked]
        kept.sort(key=lambda k: (k["queued"] is None, getattr(k["queued"], "position", 0) or 0))
        lobby_cards.append({
            "in_use": in_use, "kept": kept, "exit": (exits.get(account.pk) or {}).get("now"),
            "detours": (exits.get(account.pk) or {}).get("detours") or [],
            "account": account, "org": "" if account.organization_id == platform_id else org_name(account.organization_id),
            "node": account.node.name if account.node_id else "", "people": characters.get(account.pk, {"on": 0, "off": 0, "worlds": []}),
            "treaties": treaties.get(account.pk) if in_use else None, "stopped": not account.active,
            "parked": [r["label"] for r in parked],
            "left": [{"label": r["label"], "now": account_label(r["holder_id"])} for r in left],
        })

    # proxies more than one lobby went through
    alerts = []
    from .replacement import month_summary

    replacements = month_summary(now)
    for row in rows:
        if row["lobbies"] < 2:
            continue
        if row["proxy"].pk in replacements["replaced_ids"] and not row["proxy"].active:
            continue                            # N-328: Webshare replaced it; the address left the list
        used_by = sorted(row["users"], key=lambda a: row["spans"].get(a, (now, now))[0])
        # N-391: only what is a problem today; the rest is history (tab "Vários lobbies" and Partilha de IP > Histórico)
        lately = [a for a in used_by if row["spans"].get(a, (now, now - timedelta(days=99)))[1] >= now - RECENT]
        if len(lately) < 2:
            continue
        alerts.append({
            "row": row,
            "title": f"{row['label']} passou por {row['lobbies']} lobbies" + (f" de {row['orgs']} organizações" if row["orgs"] > 1 else ""),
            "people": [{"label": account_label(a), "from": row["spans"].get(a, (None, None))[0],
                        "to": row["spans"].get(a, (None, None))[1], "now": a == row["holder_id"]} for a in used_by],
            "keeps": row["owner"],
        })

    total_stock = stock["free"] + stock["used"] + stock["reserve"] + stock["parked"]
    reasons = {"login": "falhou no login", "stuck": "guardado e falhando", "extra": "sobrando no lobby", "manual": "à mão"}
    for item in line["items"]:
        item.reason_text = reasons.get(item.reason, item.reason)
        item.address_shown = show(item.address)
    return {
        "rows": shown, "tabs": [(key, label, counts.get(key, 0)) for key, label in TABS], "tab": tab,
        "org": org, "lobby": lobby, "world": world, "people": people, "full": full,
        "scope_query": "".join(f"&{key}={quote(value)}" for key, value in
                               (("org", org), ("lobby", lobby), ("world", world), ("people", people)) if value),
        "world_choices": sorted({w["server"] for pk, c in characters.items() if pk in by_account for w in c["worlds"] if w["server"]}),
        "scope_orgs": len({c["account"].organization_id for c in lobby_cards}),
        "org_name": dict([("platform", "Plataforma"), ("lent", "Emprestados")], **org_choices).get(org, ""),
        "lobby_name": next((a.label for a in accounts.values() if str(a.pk) == lobby), ""),
        "org_choices": sorted(org_choices.items(), key=lambda item: item[1].lower()),
        "lobby_choices": sorted(((str(a.pk), a.label) for a in accounts.values()
                                 if a.pk in by_account or any(r["holder_id"] == a.pk for r in rows)), key=lambda i: i[1].lower()),
        "lobby_cards": lobby_cards, "alerts": alerts[:6], "more_alerts": max(0, len(alerts) - 6),
        "stock": {**stock, "lobbies": len(stock["lobbies"]), "total": total_stock,
                  "pct": {k: round(100 * stock[k] / total_stock) if total_stock else 0 for k in ("free", "used", "reserve", "parked")}},
        "proxy_maintenance": {
            "at": last_run(), "tested": result.get("tested", 0), "passed": result.get("passed", 0),
            "replaced": len(result.get("nodes_replaced") or []) + len(result.get("accounts_replaced") or []),
            "without": result.get("without_proxy") or [],
        },
        "webshare_quota": _quota(quota),
        "swap_line": line,
        "replacements_held": (result.get("replacements") or {}).get("held", ""),
    }
