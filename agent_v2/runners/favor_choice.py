"""Which prize the leftover favor buys (N-457). Pure rules, no request to the game.

A prize is {"cost", "amount", "blocked"} as read from the Recompensas tab. The list, the amounts and what is blocked
change with the account and with the city the tab is opened in, so they are read before every trade. The button off
says why in its tooltip: the prize is recharging (7 days after a trade) or does nothing in the current city.
"""
from __future__ import annotations

from typing import Any

GRACE_COST = 100
BAR_FULL = 1000
GOODS = ("wood", "wine", "marble", "crystal", "sulfur")
BOOST_GOOD = {"boost_wine": 1, "boost_marble": 2, "boost_crystal": 3, "boost_sulfur": 4}   # luxury good of the city
WORTH_AMOUNT = 1000      # a trade for what is lacking brings at least this much...
WORTH_SHARE = 0.10       # ...or this share of what lacks


def shrine_need(cities: list[dict[str, Any]] | None) -> tuple[int, int]:
    """(grace of every god in use, the same plus what their bars still lack)."""
    grace = bars = 0
    for city in cities or []:
        for god in ((city.get("shrine_state") or {}).get("gods") or {}).values():
            progress = int((god or {}).get("progress") or 0)
            if progress <= 0 and int((god or {}).get("grace_seconds") or 0) <= 0:
                continue
            grace += GRACE_COST
            bars += max(0, BAR_FULL - progress)
    return grace, grace + bars


def reserve_for(favor: int, ceiling: int, fixed: int | None, cities: list[dict[str, Any]] | None) -> int:
    """Favor kept for the shrine. Automatic: grace and unfilled bars; near the limit only the grace, because favor
    above the limit is lost."""
    if fixed is not None:
        return max(0, fixed)
    grace, need = shrine_need(cities)
    return grace if favor >= ceiling else need


def city_for(key: str, cities: list[dict[str, Any]] | None) -> str:
    """The city the tab has to be opened in for a prize that only works where its good is produced; "" = none has it."""
    good = BOOST_GOOD.get(key)
    for city in cities or []:
        if good is None or int(city.get("produced_tradegood") or city.get("tradegood") or 0) == good:
            return str(city.get("id") or "")
    return ""


def next_trade(*, favor: int, reserve: int, ceiling: int, order: list[str], prizes: dict[str, dict[str, Any]],
               lacking: dict[str, int] | None = None, room: dict[str, int] | None = None) -> tuple[str, str]:
    """(prize, reason) of the next trade, or ("", reason) when the favor waits.

    lacking: what works and the Workshop still need, by good. room: free space in the city that receives; a good
    without room is skipped.
    """
    free = favor - reserve
    usable = []
    for key in order:
        prize = prizes.get(key)
        if not prize or prize.get("blocked"):
            continue
        if key in GOODS and room is not None and key in room and int(prize.get("amount") or 0) > room[key]:
            continue
        usable.append(key)
    if not usable:
        return "", "nothing_available"
    cost = {key: int(prizes[key].get("cost") or 0) for key in usable}

    needs = lacking or {}
    short = []
    for key in usable:
        need, amount = int(needs.get(key) or 0), int(prizes[key].get("amount") or 0)
        if key in GOODS and need > 0 and (amount >= WORTH_AMOUNT or amount >= need * WORTH_SHARE):
            short.append((-need, usable.index(key), key))
    for _need, _pos, key in sorted(short):
        if cost[key] <= free:
            return key, "lacking"

    if cost[usable[0]] <= free:
        return usable[0], "order"
    if favor >= ceiling:
        for key in usable[1:]:
            if cost[key] <= free:
                return key, "near_limit"
    return "", "saving"
