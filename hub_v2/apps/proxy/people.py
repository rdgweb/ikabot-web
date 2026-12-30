"""N-391: who is behind each lobby's exit, in the same words and with the same numbers on Proxies and on Partilha de IP.

A character is "on" exactly when Partilha de IP considers it (sharing.accounts): active, not blocked, in an active lobby
of an active agent. The others stay listed, by world, but never count as people sharing an address today.
"""
from __future__ import annotations

from collections import defaultdict


def characters() -> dict:
    """{account pk: {"on", "off", "worlds": [{"server", "on", "blocked", "off"}]}}, worlds in use first."""
    from apps.accounts.models import GameAccount

    found = defaultdict(lambda: defaultdict(lambda: {"on": 0, "blocked": 0, "off": 0}))
    for account_id, server, active, blocked, lobby, node in GameAccount._base_manager.values_list(
            "account_id", "server_id", "active", "blocked", "account__active", "account__node__active"):
        state = "blocked" if blocked else "on" if active and lobby and node else "off"
        found[account_id][server or ""][state] += 1
    out = {}
    for account_id, worlds in found.items():
        rows = [{"server": server, **counts} for server, counts in worlds.items()]
        rows.sort(key=lambda w: (-w["on"], w["server"]))
        out[account_id] = {"worlds": rows, "on": sum(w["on"] for w in rows),
                           "off": sum(w["blocked"] + w["off"] for w in rows)}
    return out


def agreements() -> dict:
    """{account pk: {"active", "pending", "missing", "unknown", "total"}}: the pairs of the lobby's own characters in the
    same world, which leave through the same address."""
    from apps.diplomacy import sharing

    out = defaultdict(lambda: {"active": 0, "pending": 0, "missing": 0, "unknown": 0, "total": 0})
    for row in sharing.pairs(sharing.accounts(everyone=True)):
        a, b = row["a"], row["b"]
        if not b.pk or a.account_id != b.account_id:
            continue
        state = row["state"] if row["state"] in ("active", "missing") else "pending" if row["state"] in ("pending", "incoming") else "unknown"
        out[a.account_id][state] += 1
        out[a.account_id]["total"] += 1
    return dict(out)
