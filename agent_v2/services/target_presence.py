"""Is the target still where it was? Deleted accounts leave the map and the game only says "city not found"."""
from __future__ import annotations


def target_left(island: dict, island_id: str, target_city_id: str, target_owner_id: str = "") -> str:
    """"target_gone" / "target_owner_changed" when the island just read no longer has the target, "target_vacation" when
    its player is on vacation (N-428: the game refuses the raid, and no spy report ever came from one); "" otherwise.

    Only a complete reading of the right island counts: a failed or empty one says nothing about the target.
    """
    cities = (island or {}).get("cities") or []
    if not cities or str(island.get("island_id") or "") != str(island_id):
        return ""
    city = next((c for c in cities if str(c.get("id") or "") == str(target_city_id)), None)
    if city is None:
        return "target_gone"
    owner = str(city.get("owner_id") or "")
    if owner and target_owner_id and owner != str(target_owner_id):
        return "target_owner_changed"
    return "target_vacation" if city.get("state") == "vacation" else ""


def says_on_vacation(message: str) -> bool:
    """The game's refusal when the target's player is on vacation."""
    text = str(message or "").casefold()
    return "de férias" in text or "on vacation" in text or "vacation mode" in text


def says_city_not_found(message: str) -> bool:
    text = str(message or "").casefold()
    return ("cidade desejada" in text and "encontrad" in text) or ("city" in text and ("could not be found" in text or "cannot be found" in text))
