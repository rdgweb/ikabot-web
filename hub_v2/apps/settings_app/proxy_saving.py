"""N-461: how the agents save proxy traffic, each part with its own switch.

The agent receives these in every config answer (one per job): turning one off is worth from the next job on and
brings back the previous way of reading, without a new version.
"""
from __future__ import annotations

import json
from datetime import datetime

from django.utils import timezone

from .utils import get_setting, set_setting

ONE_PAGE = "proxy_one_page"
SHARED_SHIPS = "proxy_shared_ships"
SHORT_READ_ACCOUNT = "proxy_short_read_account"
SHORT_READ_RESULT = "proxy_short_read_result"
KEYS = (ONE_PAGE, SHARED_SHIPS, SHORT_READ_ACCOUNT, SHORT_READ_RESULT)

# what the agent calls each piece of data -> what the person reads
FIELD_NAMES = {
    "cidade": "cidade errada", "estoque": "estoque", "armazem": "armazém", "mercado": "mercado", "bem": "bem de luxo",
    "producao": "produção", "vinho": "vinho", "pontos": "pontos de ação", "obras": "obras", "resposta": "sem resposta",
    "comparacao": "não comparada",
}


def is_on(key: str) -> bool:
    return get_setting(key, "1") == "1"


def for_agent() -> dict:
    return {ONE_PAGE: is_on(ONE_PAGE), SHARED_SHIPS: is_on(SHARED_SHIPS), SHORT_READ_ACCOUNT: get_setting(SHORT_READ_ACCOUNT, "")}


def save(*, one_page: bool, shared_ships: bool, account_id: str) -> None:
    set_setting(ONE_PAGE, "1" if one_page else "0")
    set_setting(SHARED_SHIPS, "1" if shared_ships else "0")
    if account_id != get_setting(SHORT_READ_ACCOUNT, ""):
        set_setting(SHORT_READ_ACCOUNT, account_id)
        set_setting(SHORT_READ_RESULT, "")      # another character: the count starts again


def result() -> dict:
    try:
        value = json.loads(get_setting(SHORT_READ_RESULT, "") or "{}")
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def _count(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def record_comparison(game_account_id, report) -> None:
    """Adds one status reading to the count. Ignored when it is not from the character being compared."""
    if not isinstance(report, dict) or str(game_account_id) != get_setting(SHORT_READ_ACCOUNT, "") or not _count(report.get("checked")):
        return
    now, total = timezone.now().isoformat(), result()
    fields = dict(total.get("fields") or {})
    for name, times in (report.get("fields") or {}).items():
        name = str(name)[:60]
        if name in fields or len(fields) < 40:
            fields[name] = _count(fields.get(name)) + _count(times)
    cities = list(dict.fromkeys([*(total.get("cities") or []), *(str(c)[:40] for c in report.get("cities") or [])]))[:20]
    set_setting(SHORT_READ_RESULT, json.dumps({
        "since": total.get("since") or now, "last": now, "checked": _count(total.get("checked")) + _count(report.get("checked")),
        "different": _count(total.get("different")) + _count(report.get("different")), "fields": fields, "cities": cities,
    }))


def card() -> dict:
    """What the settings card shows."""
    from apps.accounts.models import GameAccount
    from apps.jobs.services.eligibility import enabled_game_accounts

    total, names = result(), {}
    for name, times in (total.get("fields") or {}).items():
        group = name.split(":", 1)[0]
        label = "dados da cidade" if name.startswith("cidade:") else FIELD_NAMES.get(group, group)
        names[label] = names.get(label, 0) + _count(times)
    return {
        "one_page": is_on(ONE_PAGE), "shared_ships": is_on(SHARED_SHIPS), "account": get_setting(SHORT_READ_ACCOUNT, ""),
        "accounts": list(GameAccount.objects.filter(enabled_game_accounts()).order_by("name").values_list("pk", "name", "server_id")),
        "checked": _count(total.get("checked")), "different": _count(total.get("different")),
        "fields": sorted(names, key=names.get, reverse=True)[:4], "cities": (total.get("cities") or [])[:4],
        "since": datetime.fromisoformat(total["since"]) if total.get("since") else None,
    }
