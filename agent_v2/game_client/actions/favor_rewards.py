"""Recompensas (daily tasks): the prizes the game gives for favor (N-457).

Read:   view=dailyTasksRewards&activeTab=tab_dailyTasksRewards
        updateTemplateData.currentRewards = {id: {name, favour, class, rewardAmount, "3": free in this city}}
        rewardButton<id>.class, rewardButtonTooltip<id>.text (why the button is off), cooldownEnd<id>.countdown
Trade:  action=ChangeFavorIntoReward&rewardId=<id>
Each prize once every 7 days; a production bonus counts on every island, but its button works only in some cities.

Source: the tab read in two cities of one account, 31/12/2026.
"""

from __future__ import annotations

import re
from typing import Any

from ..constants import GAME_AJAX_HEADERS
from ..exceptions import ActionError
from .base_action import BaseAction

_CLASS_KEYS = {
    "wood": "wood", "wine": "wine", "marble": "marble", "glass": "crystal", "sulfur": "sulfur", "gold": "gold",
    "research_cost": "research", "premiumAccount": "premium", "badTaxAccountant": "gold_income",
    "resourceBonus": "boost_wood", "wineBonus": "boost_wine", "marbleBonus": "boost_marble",
    "crystalBonus": "boost_crystal", "sulfurBonus": "boost_sulfur",
    "dailyRewardBoostPan": "bless_pan", "dailyRewardBoostDionysus": "bless_dionysus", "dailyRewardBoostTyche": "bless_tyche",
    "dailyRewardBoostPlutus": "bless_plutus", "dailyRewardBoostTheia": "bless_theia", "dailyRewardBoostHephaestos": "bless_hephaestus",
}
_RESOURCES = {"resource": "wood", "1": "wine", "2": "marble", "3": "crystal", "4": "sulfur"}


def _int(value: Any) -> int:
    return int(re.sub(r"[^\d]", "", str(value or "")) or 0)


def prize_key(css_class: str) -> str:
    """The name the hub uses; a unit is unit_<the game's class>. "" = something new, left alone."""
    names = str(css_class or "").split()
    for name in names:
        if name in _CLASS_KEYS:
            return _CLASS_KEYS[name]
    return "unit_" + names[-1] if len(names) == 2 and names[0] == "icon40" else ""


def read_block(enabled: bool, tooltip: str, *, cost: int, favor: int) -> tuple[str, int]:
    """(why the button is off, seconds until it comes back). Short of favor is not a block: the favor grows."""
    if enabled:
        return "", 0
    left = re.search(r"(?:(\d+)\s*D)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?\s*$", str(tooltip or "").strip(), re.I)
    seconds = sum(int(n or 0) * unit for n, unit in zip(left.groups(), (86400, 3600, 60))) if left else 0
    if seconds:
        return "recharging", seconds
    if "cidade atual" in str(tooltip or "").lower():
        return "city", 0
    return ("", 0) if favor < cost else ("unknown", 0)


class FavorRewardsAction(BaseAction):
    def _params(self, city_id: int, **extra: str) -> dict[str, str]:
        return {**extra, "cityId": str(city_id), "currentCityId": str(city_id), "backgroundView": "city",
                "actionRequest": self.client._action_request, "ajax": "1"}

    def get_state(self, *, city_id: int, **kwargs: Any) -> dict[str, Any]:
        resp = self.client._request("POST", self.client._server_url, headers=GAME_AJAX_HEADERS, data=self._params(
            city_id, view="dailyTasksRewards", activeTab="tab_dailyTasksRewards"))
        try:
            payload = resp.json()
        except Exception as exc:
            raise ActionError("Invalid dailyTasksRewards response", action="favor_rewards_state") from exc
        return self.parse(payload)

    def redeem(self, *, city_id: int, reward_id: int, **kwargs: Any) -> None:
        """Ask for the trade. What it did is known only by reading the tab again."""
        resp = self.client._request("POST", self.client._server_url, headers=GAME_AJAX_HEADERS, data=self._params(
            city_id, action="ChangeFavorIntoReward", rewardId=str(int(reward_id)), templateView="dailyTasksRewards"))
        try:
            self._take_token(resp.json())
        except ValueError:
            return

    def _take_token(self, payload: Any) -> None:
        for item in payload if isinstance(payload, list) else []:
            if isinstance(item, list) and len(item) > 1 and item[0] == "updateGlobalData" and isinstance(item[1], dict):
                token = str(item[1].get("actionRequest") or "").strip()
                if token:
                    self.client._action_request = token

    def parse(self, payload: Any) -> dict[str, Any]:
        self._take_token(payload)
        parts = {i[0]: i[1] for i in payload if isinstance(i, list) and len(i) > 1} if isinstance(payload, list) else {}
        data = parts.get("updateTemplateData")
        rewards = data.get("currentRewards") if isinstance(data, dict) else None
        if not isinstance(rewards, dict) or not rewards:
            raise ActionError("Rewards missing in dailyTasksRewards", action="favor_rewards_state")
        favor = _int(data.get("currentFavour"))
        prizes: dict[str, dict[str, Any]] = {}
        for reward_id, item in rewards.items():
            key = prize_key(item.get("class"))
            if not key or not str(reward_id).isdigit():
                continue
            cost = _int(item.get("favour"))
            button = str((data.get(f"rewardButton{reward_id}") or {}).get("class") or "")
            tooltip = str((data.get(f"rewardButtonTooltip{reward_id}") or {}).get("text") or "")
            count = (data.get(f"cooldownEnd{reward_id}") or {}).get("countdown") or {}
            wait = max(0, int(count.get("enddate") or 0) - int(count.get("currentdate") or 0))
            blocked, left = ("recharging", wait) if wait else read_block(
                "button_disabled" not in button and item.get("3") is not False, tooltip, cost=cost, favor=favor)
            prizes[key] = {"id": int(reward_id), "name": str(item.get("name") or "").strip(), "cost": cost,
                           "amount": _int(item.get("rewardAmount")), "blocked": blocked, "wait": left}
        world = parts.get("updateGlobalData") if isinstance(parts.get("updateGlobalData"), dict) else {}
        stock = (world.get("headerData") or {}).get("currentResources") or {}
        return {"favor": favor, "prizes": prizes, "city_id": str((world.get("backgroundData") or {}).get("id") or ""),
                "stock": {name: int(float(stock.get(raw) or 0)) for raw, name in _RESOURCES.items() if raw in stock}}
