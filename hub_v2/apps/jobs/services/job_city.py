"""The city a job is about, by name: the lists of jobs never show the number the game gives a city."""

from __future__ import annotations


def job_city(inputs: dict, city) -> str:
    """`city(id)` gives the name of a city of the account, or "". A route reads "Atenas → Esparta"."""
    def named(name_key, *id_keys) -> str:
        return str(inputs.get(name_key) or "").strip() or next(filter(None, (city(inputs.get(key)) for key in id_keys if inputs.get(key))), "")

    target = inputs.get("raid_target") if isinstance(inputs.get("raid_target"), dict) else {}
    goal = named("target_city_name", "target_city_id") or str(target.get("name") or "").strip()
    if goal:      # a spy mission, a raid or a purchase: what matters is where it goes
        owner = str(inputs.get("target_owner") or target.get("owner") or "").strip()
        return f"{goal}, de {owner}" if owner and owner != "?" else goal
    own = named("city_name", "city_id", "city")
    if own:
        return own
    origin, end = named("from_city_name", "from_city", "from_city_id"), named("to_city_name", "to_city", "to_city_id")
    return " → ".join(filter(None, (origin, end)))
