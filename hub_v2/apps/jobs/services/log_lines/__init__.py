"""What each log line says, in the words of someone who plays (N-465). How a rule is written: engine.py."""

from . import (  # noqa: F401  (each file registers its lines)
    academy, account, alert, alliance, barbarians, black_market, buildings, city_work, colony, common, construction, daily, diplomacy, distribute,
    donate, islands, market, messages, movements, piracy, production, raid, research, ships, shrine, spy, station, status, temple, theatre, trade,
    training, transport, wine, workshop, world_spy,
)
import html
import re

from .engine import tell as _tell
from .engine import why
from .spy import is_mission_data, mission_table  # noqa: F401

# the files with the lines of each action
ACTIONS = {
    2: ("transport",), 10: ("transport",), 3: ("distribute", "transport"),
    15: ("spy",), 16: ("world_spy",), 100: ("status",), 701: ("alert",), 30: ("diplomacy",), 13: ("movements",), 17: ("piracy",),
    1002: ("construction",), 702: ("wine",), 1006: ("donate",), 1005: ("training",),
    601: ("islands",), 6: ("daily",), 1008: ("raid", "transport"), 812: ("market",),
    1203: ("workshop",), 1205: ("workshop",), 37: ("theatre",), 1001: ("buildings",), 35: ("temple",), 11: ("temple",), 703: ("alliance",),
    1007: ("shrine",), 39: ("shrine",), 23: ("production",), 1202: ("station",), 821: ("colony",), 18: ("research",),
    19: ("barbarians",), 31: ("messages",), 32: ("messages",), 29: ("ships",), 26: ("academy",), 27: ("academy",),
    801: ("trade", "market"), 802: ("trade",), 8: ("trade",), 9: ("trade",), 810: ("trade",), 811: ("trade",), 803: ("black_market",), 804: ("black_market",), 808: ("black_market",), 8031: ("black_market",), 813: ("trade",),
    25: ("account",), 28: ("account",), 33: ("account",), 101: ("account",), 9004: ("account",),
    820: ("city_work",), 1204: ("city_work",), 1302: ("city_work",), 1303: ("city_work",), 9002: ("city_work",),
    5: ("shrine",), 36: ("shrine",), 34: ("movements",), 38: ("movements",), 602: ("islands",), 704: ("alliance",), 705: ("alliance",),
    901: ("donate",), 902: ("donate",), 1003: ("distribute", "transport"),
}


def tell(message: str, context) -> dict | None:
    return _tell(message, context, ("common", *ACTIONS.get(context.action_code, ())))


def plain(message: str, context) -> str:
    """The same line without pictures or markup, for a notice (N-468)."""
    told = tell(message, context) or {}
    parts = [html.unescape(re.sub(r"<[^>]+>", "", str(told.get(key) or ""))).strip() for key in ("text", "note")]
    return " · ".join(part for part in parts if part) or why(message)
