"""N-461: ways of reading less from the game that the operator can turn off in the hub, without a new version.

The hub sends them in "system_settings" of every config answer (one per job), so a change is worth from the next job
on. Off until the hub says otherwise: an older hub keeps the agent reading everything, as before.
"""

from __future__ import annotations

from typing import Any

ONE_PAGE = "proxy_one_page"                # the game's first page is not downloaded again right after
SHARED_SHIPS = "proxy_shared_ships"        # one look at the port serves every waiting shipment of the character
SHORT_READ_ACCOUNT = "proxy_short_read_account"   # game account whose cities are also read short, to compare

_values: dict[str, Any] = {}


def update(config: Any) -> None:
    settings = config.get("system_settings") if isinstance(config, dict) else None
    if isinstance(settings, dict):
        for key in (ONE_PAGE, SHARED_SHIPS, SHORT_READ_ACCOUNT):
            _values[key] = settings.get(key)


def on(key: str) -> bool:
    return _values.get(key) is True


def text(key: str) -> str:
    return str(_values.get(key) or "").strip()
