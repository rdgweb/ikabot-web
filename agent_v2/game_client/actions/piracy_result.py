"""How a pirate raid ended, from the news of the towns (N-458).

Read:   view=tradeAdvisor[&offset=10&lastRead=<id>]   ten messages a page, newest first
        a raid is a row of the category "piracy" that links to the player (avatarId) and to the raided town (cityId):
        "Vitória! ... saqueaste 23507 pontos de captura." / "Derrota! ... a tripulação de piratas na fortaleza inimiga
        era demasiado forte."
The message comes when the raid lands. Its date is in the time of the game, which is ahead of UTC.

Source: the screen read in one account, 31/12/2026.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any

from ..constants import GAME_AJAX_HEADERS
from .base_action import BaseAction

PAGE = 10
PAGES = 5
EARLY = 600          # s: the landing the agent works out may be a little after the real one


def read_page(text: str) -> dict[str, Any]:
    """{"raids": [{"when", "city_id", "avatar_id", "result", "points"}], "oldest", "offsets": {offset: lastRead}}.
    result: won, empty (won, without points) or lost."""
    try:
        blocks = json.loads(text)
    except (TypeError, ValueError):
        blocks = []
    html = next((part for block in blocks if isinstance(block, list) and len(block) > 1 and block[0] == "changeView"
                 and isinstance(block[1], list) for part in block[1] if isinstance(part, str) and "inboxCity" in part), "")
    raids, dates = [], []
    for row in re.findall(r"<tr\b.*?</tr>", html, re.S):
        date = re.search(r'class="date">\s*(\d{1,2}\.\d{1,2}\.\d{4} \d{1,2}:\d{2})', row)
        subject = re.search(r'class="subject">(.*?)</td>', row, re.S)
        if not date or not subject:
            continue
        when = datetime.strptime(date.group(1), "%d.%m.%Y %H:%M")
        dates.append(when)
        said = subject.group(1)
        player, town = re.search(r"avatarId=(\d+)", said), re.search(r"cityId=(\d+)", said)
        words = re.sub(r"<[^>]+>", " ", said).strip().lower()
        if "category piracy" not in row or not player or not town or not words.startswith(("vitória", "derrota")):
            continue
        number = re.search(r"saqueaste\s+([\d.,]+)\s+pontos", words)
        points = int(re.sub(r"\D", "", number.group(1)) or 0) if number else 0
        raids.append({"when": when, "city_id": town.group(1), "avatar_id": player.group(1), "points": points,
                      "result": "lost" if words.startswith("derrota") else "won" if points else "empty"})
    return {"raids": raids, "oldest": min(dates, default=None),
            "offsets": dict(re.findall(r"offset=(\d+)(?:&amp;|&)lastRead=(\d+)", html))}


class PiracyResultAction(BaseAction):
    def execute(self, city_id: int | str, target_city_id: str, avatar_id: str, landed: int) -> dict[str, Any] | None:
        """{"result", "points"} of the raid on that town that landed then; None when there is no message of it."""
        since = datetime.fromtimestamp(landed - EARLY, timezone.utc).replace(tzinfo=None)
        more: dict[str, str] = {}
        for page in range(PAGES):
            response = self.client._request("POST", self.client._server_url, data={
                "view": "tradeAdvisor", "oldView": "tradeAdvisor", "cityId": str(city_id), "currentCityId": str(city_id),
                "backgroundView": "city", "actionRequest": self.client._action_request, "ajax": "1", **more}, headers=GAME_AJAX_HEADERS)
            token = re.search(r'"actionRequest"\s*:\s*"([a-f0-9]{32})"', response.text)
            if token:
                self.client._action_request = token.group(1)
            read = read_page(response.text)
            for raid in read["raids"]:
                if raid["when"] >= since and (raid["city_id"], raid["avatar_id"]) == (str(target_city_id), str(avatar_id)):
                    return {"result": raid["result"], "points": raid["points"]}
            offset = str((page + 1) * PAGE)
            if read["oldest"] is None or read["oldest"] < since or offset not in read["offsets"]:
                return None
            more = {"offset": offset, "lastRead": read["offsets"][offset]}
            time.sleep(1.0)
        return None
