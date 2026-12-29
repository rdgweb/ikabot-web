"""Naval evidence belongs to one target and one sortie. Times below are UTC epochs."""
from datetime import datetime
from html import unescape
import re
from zoneinfo import ZoneInfo

SCATTER = 4 * 3600
MARGIN = 10 * 60
LEAD = 10 * 60
MAX_CHECKS = 6


def same_island(snapshot, source, island):
    return any(str(city.get("id")) == str(source) and str(city.get("island_id") or "") == str(island)
               for city in snapshot.get("cities") or [] if isinstance(city, dict)) and str(island) not in ("", "0")


def can_coordinate(inputs):
    observed = inputs.get("observed_fleet") or {}
    if observed:
        return bool(inputs.get("garrison_report")) and set(map(str, observed)) <= {"218", "219", "220", "212", "217"}
    return bool(inputs.get("_scatter_confirmed"))


def dispatch_delay(now, travel, naval_eta, *, confirmed):
    """None means the arrival is unsafe. Do not confuse the lead with the safety margin."""
    if not travel or travel < 0 or not naval_eta:
        return None
    arrival = now + travel
    if arrival > naval_eta + SCATTER - MARGIN:
        return None
    return 0 if confirmed else max(0, naval_eta + LEAD - arrival)


def occupied(advisor, city):
    html = unescape(advisor.get("occupied_ports_html") or "")
    return any(re.search(r"(?:[?&](?:cityId|destinationCityId|targetCityId|selectCity)=|data-city-id=['\"]?)"
                         + re.escape(str(city)) + r"\b", row, re.I)
               for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.I | re.S))


def fleet_eta(advisor, source, target, now):
    times = []
    for m in advisor.get("movement_details") or []:
        if not m.get("is_own") or m.get("is_returning") or m.get("troops") or m.get("army_amount"):
            continue
        mission = " ".join(str(m.get(k) or "") for k in ("mission", "mission_key", "mission_text")).lower()
        if "blockad" not in mission and "bloque" not in mission and "ocupar porto" not in mission:
            continue
        if (str((m.get("origin") or {}).get("cityId")) == str(source)
                and str((m.get("target") or {}).get("cityId")) == str(target)
                and int(m.get("event_time") or 0) > now):
            times.append(int(m["event_time"]))
    return times[0] if len(times) == 1 else 0


def naval(detail):
    return bool(re.search(r"batalha (?:no mar|marítima|naval)|sea battle|naval battle",
                          detail.get("html") or "", re.I))


def naval_result(client, inputs, now):
    source = int(inputs["_blockade_origin"])
    target = str(inputs["target_city_id"])
    eta = int(inputs.get("_naval_eta") or 0)
    if not eta:
        return None
    matches = (row for row in client.fetch_combat_reports(source, limit=100)
               if str(row.get("city_id_target")) == target)
    for row in sorted(matches, key=lambda r: int(r["combat_id"]), reverse=True)[:6]:
        detail = client.fetch_combat_report_detail(source, int(row["combat_id"]))
        if not naval(detail):
            continue
        attacking = re.search(r'class="attacker[^"]*"[^>]*>.*?<span>(.*?)</span>', detail["html"], re.S)
        if attacking:
            origins = re.findall(r"[?&]cityId=(\d+)", unescape(attacking.group(1)))
            if origins and str(source) not in origins:
                continue
        try:
            fought = int(datetime.strptime(detail["date"], "%d.%m.%Y %H:%M:%S")
                         .replace(tzinfo=ZoneInfo("Europe/Berlin")).timestamp())
        except (KeyError, ValueError):
            continue
        earliest = max(eta - 120 if inputs.get("_naval_seen") else 0, inputs.get("_naval_sent", 0))
        if fought < earliest or fought > now + 60:
            continue
        if row.get("result") == "defeat":
            return "defeat", fought
        if row.get("result") != "victory":
            return "ongoing", fought
        text = " ".join(unescape(re.sub("<[^>]*>", " ", detail["html"])).split()).lower()
        defender = (detail.get("defender") or "").split("[")[0].strip().lower()
        if defender and re.search(re.escape(defender) + r"(?:\[[^\]]*\])? se retiraram por .*?linha de batalha principal", text):
            return "scatter", fought
        # Only treat ships actually lost in this naval battle as destroyed.
        known = inputs.get("observed_fleet") or {}
        if known:
            rounds = client.fetch_combat_detailed_report(source, int(row["combat_id"]))
            losses = rounds.get("defender_losses") or {}
            if all(int(losses.get(str(uid), 0)) >= int(count) for uid, count in known.items()):
                return "destroyed", fought
        return None
    return None
