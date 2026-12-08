"""Friends (action 40), read only.

One ajax call with view=noViewChange (the screen does not change); the game returns
the friend list in updateGlobalData.friends.
Writes a "FRIENDS_LIST {json}" line to the job log, which the accounts panel reads.

Game fields used: friendId, name, position, activity_state (1 online, 2 offline,
4 inactive), lastclick (UTC epoch of the last click), vacation_mode, inactive,
banned, ally_tag. "time" in updateGlobalData = server time (UTC).
"""

from __future__ import annotations

import json
from typing import Any

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult

LOG_MARKER = "FRIENDS_LIST "


def _int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def parse_friends(payload) -> tuple[list[dict], int] | None:
    """(friends, server time), or None when the answer does not carry the list."""
    if not isinstance(payload, list):
        return None
    for entry in payload:
        if isinstance(entry, list) and len(entry) > 1 and entry[0] == "updateGlobalData" and isinstance(entry[1], dict):
            data = entry[1]
            raw = data.get("friends")
            if raw is None:
                return None
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw) if raw.strip() else {}
                except (TypeError, ValueError):
                    return None
            items = raw.values() if isinstance(raw, dict) else (raw or [])
            friends = []
            for f in items:
                if not isinstance(f, dict) or not str(f.get("friendId", "")).isdigit():
                    continue
                friends.append({
                    "id": str(f["friendId"]),
                    "name": str(f.get("name") or "")[:64],
                    "pos": _int(f.get("position")),
                    "state": _int(f.get("activity_state")),
                    "last_click": _int(f.get("lastclick")),
                    "vacation": _flag(f.get("vacation_mode")),
                    "inactive": _flag(f.get("inactive")),
                    "banned": _flag(f.get("banned")),
                    "ally": str(f.get("ally_tag") or "")[:16],
                })
            friends.sort(key=lambda x: x["pos"])
            return friends, _int(data.get("time"))
    return None


@register_runner(40)
class FriendsRunner(BaseRunner):

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        creds = self.resolve_credentials(aid, dict(job.get("inputs") or {}), game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)

        snapshot = self.hub.get_snapshot(game_account_id=ga_id)
        cities = (snapshot or {}).get("cities") or []
        city_id = str((cities[0] or {}).get("id") or "") if cities else ""

        params = {"view": "noViewChange", "ajax": "1", "actionRequest": client._action_request}
        if city_id:
            params.update(backgroundView="city", currentCityId=city_id, cityId=city_id)
        # _ajax_get refreshes the client's actionRequest and returns the original answer in "raw"
        parsed = client._ajax_get("noViewChange", params)
        self.save_game_client(ga_id, client)

        result = parse_friends(parsed.get("raw"))
        if result is None:
            self.log(jid, "error", "Amigos: a resposta do jogo nao trouxe a lista (updateGlobalData.friends)")
            return RunnerResult(success=False, data={"error": "friends_missing"})

        friends, server_time = result
        online = sum(1 for f in friends if f["state"] == 1)
        self.log(jid, "info", "Amigos: %d na lista, %d online" % (len(friends), online))
        self.log(jid, "info", LOG_MARKER + json.dumps({"v": 1, "server_time": server_time, "friends": friends},
                                                      ensure_ascii=False, separators=(",", ":")))
        return RunnerResult(success=True, data={"status": "ok", "friends": len(friends), "online": online})
