"""
Agent API: salva batch de relatórios de espionagem.

POST /api/agent/espionage/reports/
Auth: AgentTokenAuthentication + IsAgent
"""

from __future__ import annotations

import logging
import math
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import GameAccount
from apps.game.services.workshop import ship_capacity
from apps.jobs.services.eligibility import enabled_game_accounts
from apps.settings_app.models import AppSetting
from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent

from ..models import SpyReport
from .serializers import SpyReportsSaveSerializer

logger = logging.getLogger(__name__)

_RESOURCE_NAMES = {
    "Madeira": "wood", "Wood": "wood",
    "Vinho": "wine", "Wine": "wine",
    "Mármore": "marble", "Marble": "marble",
    "Cristal": "glass", "Crystal": "glass", "Glass": "glass",
    "Enxofre": "sulfur", "Sulfur": "sulfur",
}

# Frontline/siege unit names (PT-BR + EN + advisor cssClass) — case-insensitive
_FRONTLINE_UNITS = {
    # EN/cssClass
    "hoplite", "swordsman", "spearman", "viking", "spartan", "marksman",
    # PT-BR (snapshot.military.by_city.troops keys)
    "hoplita", "espadachim", "lanceiro", "carabineiro", "fundeiro", "arqueiro",
    "gigante a vapor", "girocóptero", "girocoptero",
}
_SIEGE_UNITS = {
    "ram", "catapult", "mortar", "balloon", "balloonbombardier",
    "aríete", "ariete", "catapulta", "morteiro", "balão-bombardeiro", "balao-bombardeiro",
    "balão bombardeiro", "balao bombardeiro",
}

# PT-BR/EN nome de unidade → unit_id (UNIT_STATS)
_NAME_TO_ID: dict[str, int] = {
    "Fundeiro": 301, "Espadachim": 302, "Hoplita": 303, "Carabineiro": 304,
    "Morteiro": 305, "Catapulta": 306, "Aríete": 307, "Ariete": 307,
    "Gigante a Vapor": 308, "Balão-Bombardeiro": 309, "Balao-Bombardeiro": 309,
    "Balão Bombardeiro": 309,
    "Cozinheiro": 310, "Médico": 311, "Medico": 311, "Girocóptero": 312,
    "Girocoptero": 312, "Arqueiro": 313, "Lanceiro": 315, "Espartano": 319,
    # Navais
    "Trireme": 210, "Lança-Chamas": 211, "Submergível": 212, "Barco Balista": 213,
    "Barco Catapulta": 214, "Barco Morteiro": 215, "Aríete a Vapor": 216,
    "Lança-Foguetes": 217, "Lancha Rápida": 218, "Porta-balões": 219, "Reparador": 220,
    "Destruidor de Conveses": 221, "Triturador de Velas": 222, "Pironavio": 223,
    "Catapulta de Pedregulhos": 224, "Rachador a Remos": 225,
}

_NAVAL_LINE_FRONT = {210, 211, 212, 216, 217, 221, 223, 225}
_NAVAL_LINE_RANGED = {213, 214, 215, 222, 224}
_NAVAL_LINE_BOMB = {219}
_NAVAL_SUPPORT = {218, 220, 201, 202, 204}

_NAVAL_LINE_PREFERENCE = {
    "front": [216, 225, 223, 211, 221, 212, 217, 210],
    "ranged": [215, 224, 214, 222, 213],
    # carriers do not fight ships: theirs are beaten by front-line ships, never by our carriers
    "bomb": [216, 225, 223, 211, 221, 212, 217, 210],
}


def _classify_naval_line(unit_id: int) -> str | None:
    if unit_id in _NAVAL_LINE_FRONT:
        return "front"
    if unit_id in _NAVAL_LINE_RANGED:
        return "ranged"
    if unit_id in _NAVAL_LINE_BOMB:
        return "bomb"
    return None


def _naval_upgrade_suppression(enemy_upgrades: dict[int, dict] | None, unit_id: int) -> int:
    raw = (enemy_upgrades or {}).get(int(unit_id)) or {}
    return max(int(raw.get("offensive") or 0), int(raw.get("defensive") or 0))


def _guess_wall_level_from_city_level(city_level: int) -> int:
    try:
        level = int(city_level or 1)
    except (TypeError, ValueError):
        level = 1
    return max(1, int(level * 0.8))


def _troops_dict_to_ids(troops: dict) -> dict[int, int]:
    """Converte {nome_pt: qty} ou {id: qty} → {unit_id: qty}."""
    out: dict[int, int] = {}
    for k, v in (troops or {}).items():
        try:
            qty = int(v)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        try:
            uid = int(k)
        except (TypeError, ValueError):
            uid = _NAME_TO_ID.get(str(k))
        if uid:
            out[uid] = out.get(uid, 0) + qty
    return out


def _parse_enemy_intel(target_city_id: str, target_owner_id: str, server_id: str, target_owner: str = "", *, organization=None) -> dict:
    """Lê reports mission 6 + 26 + 5 → enemy_units + upgrades per-unit + city_level."""
    enemy_units: dict[int, int] = {}
    enemy_fleet: dict[int, int] = {}
    enemy_upgrades: dict[int, dict] = {}  # {unit_id: {offensive, defensive}}
    needs_blockade = False
    unknown_ship = False
    city_level = 1

    # Mission 6 (Guarnição militar)
    from apps.espionage.services.garrison import latest_garrisons, adjusted_garrisons
    city = str(target_city_id)
    reports = latest_garrisons(organization, server_id, [city]) if organization else {}
    r6 = reports.get(city)
    defense, changes = adjusted_garrisons(organization, server_id, reports).get(city, ({}, ""))
    if r6:
        for cat in (defense.get("troops_data") or []):
            if not isinstance(cat, dict): continue
            cat_type = (cat.get("category_type") or "").lower()
            is_naval = "nava" in cat_type or "nava" in (cat.get("category","") or "").lower()
            for u in (cat.get("units") or []):
                name = str(u.get("name") or "").strip()
                cnt = int(u.get("count") or 0)
                if cnt <= 0: continue
                if is_naval or 200 <= _NAME_TO_ID.get(name, 0) < 300:
                    needs_blockade = True
                    uid = _NAME_TO_ID.get(name)
                    if uid:
                        enemy_fleet[uid] = enemy_fleet.get(uid, 0) + cnt
                    else:
                        unknown_ship = True
                else:
                    uid = _NAME_TO_ID.get(name)
                    if uid:
                        enemy_units[uid] = enemy_units.get(uid, 0) + cnt

    # Mission 26 — upgrades per unit_id
    from apps.espionage.services.sharing import readings

    r26_qs = (readings(organization, server_id) if organization else SpyReport.objects.filter(
        game_account__server_id=server_id)).filter(mission_id=26)
    if target_owner_id and target_owner:
        r26_qs = r26_qs.filter(Q(target_owner_id=target_owner_id) | Q(target_owner__iexact=target_owner))
    elif target_owner_id:
        r26_qs = r26_qs.filter(target_owner_id=target_owner_id)
    elif target_owner:
        r26_qs = r26_qs.filter(target_owner__iexact=target_owner)
    else:
        r26_qs = r26_qs.none()
    r26 = r26_qs.order_by("-created_at").first()
    if r26 and r26.data_json:
        for imp in (r26.data_json.get("workshop_improvements") or []):
            if not isinstance(imp, dict): continue
            uid = imp.get("unit_id")
            if uid:
                enemy_upgrades[int(uid)] = {
                    "offensive": int(imp.get("offensive") or 0),
                    "defensive": int(imp.get("defensive") or 0),
                }

    # City level: pega do WorldDumpCity (autoritativo)
    try:
        from apps.worldintel.models import WorldDumpCity
        wdc = (WorldDumpCity.objects
               .filter(game_city_id=target_city_id, dump__game_account__server_id=server_id)
               .order_by("-dump__captured_at").first())
        if wdc and wdc.level:
            city_level = int(wdc.level)
    except Exception:
        pass

    # N-112: a combat already fought there shows the real wall, and the upgrades of who was in it
    wall_level, wall_known = _guess_wall_level_from_city_level(city_level), False
    try:
        from apps.combat.services.intel import known_upgrades, known_wall_level, merge_upgrades

        seen = known_wall_level(server_id, target_city_id)
        if seen:
            wall_level, wall_known = seen, True
        enemy_upgrades = merge_upgrades(enemy_upgrades, known_upgrades(server_id, target_owner))
    except Exception:  # noqa: BLE001 - without it the guess is what there was before
        pass

    return {
        "enemy_units": enemy_units,
        "garrison_date": timezone.localtime(r6.created_at).strftime("%d/%m/%Y") if r6 else "",
        "defense_changes": changes,
        "enemy_fleet": enemy_fleet,
        "enemy_upgrades": enemy_upgrades,
        "needs_blockade": needs_blockade,
        "fleet_identified": bool(enemy_fleet) and not unknown_ship,
        "city_level": city_level,
        "wall_level": wall_level,
        "wall_known": wall_known,
    }


def _simulate_attack(own_troops_pt: dict, enemy_intel: dict,
                     own_upgrades: dict | None = None) -> dict:
    """Simula combate completo terrestre."""
    from apps.espionage.services.battle_land import simulate_land_battle
    own_units = _troops_dict_to_ids(own_troops_pt)
    if not own_units:
        return {"winner": "defender", "attacker_survivors_pct": 0.0, "rounds": 0}
    return simulate_land_battle(
        attacker_units=own_units,
        defender_units=enemy_intel.get("enemy_units") or {},
        attacker_upgrades=own_upgrades or {},
        defender_upgrades=enemy_intel.get("enemy_upgrades") or {},
        town_hall_level=enemy_intel.get("city_level") or 1,
        wall_level=enemy_intel.get("wall_level") or 15,
    )


def _recommend_units(own_troops_pt: dict, enemy_intel: dict,
                     own_upgrades: dict | None = None) -> dict:
    """Recomenda força mínima usando simulação iterativa."""
    from apps.espionage.services.battle_land import recommend_attack_force
    available = _troops_dict_to_ids(own_troops_pt)
    if not available:
        return {}
    rec = recommend_attack_force(
        available_units=available,
        defender_units=enemy_intel.get("enemy_units") or {},
        attacker_upgrades=own_upgrades or {},
        defender_upgrades=enemy_intel.get("enemy_upgrades") or {},
        town_hall_level=enemy_intel.get("city_level") or 1,
        wall_level=enemy_intel.get("wall_level") or 15,
        max_loss_pct=30.0,
    )
    return rec.get("recommended") or {}


def _recommend_fleet_for_blockade(
    own_fleet_pt: dict,
    enemy_fleet: dict[int, int] | None = None,
    enemy_upgrades: dict[int, dict] | None = None,
    own_upgrades: dict[int, dict] | None = None,
    city_level: int | None = None,
) -> dict:
    """Recomenda frota para blockade.

    A regra antiga dá o primeiro palpite; o simulador naval (N-113) confere se ele vence e,
    se não vencer, tenta mais navios até o que a cidade tem. Sem frota inimiga conhecida, ou
    se o simulador falhar, vale o palpite.
    """
    return _blockade_plan(own_fleet_pt, enemy_fleet, enemy_upgrades, own_upgrades, city_level)["fleet"]


def _blockade_plan(own_fleet_pt: dict, enemy_fleet: dict[int, int] | None = None,
                   enemy_upgrades: dict[int, dict] | None = None, own_upgrades: dict[int, dict] | None = None,
                   city_level: int | None = None) -> dict:
    """N-156: the blockade fleet and whether it beats the fleet in the port ({"fleet", "can_win"}); can_win is
    None when the port's fleet is unknown or the simulator failed, False when our fleet cannot beat it."""
    guess = _fleet_rule_for_blockade(own_fleet_pt, enemy_fleet, enemy_upgrades)
    if not enemy_fleet:
        return {"fleet": guess, "can_win": None}
    if not guess:
        return {"fleet": {}, "can_win": False}
    try:
        from apps.espionage.services.battle_sea import recommend_fleet

        rec = recommend_fleet(
            _troops_dict_to_ids(own_fleet_pt), enemy_fleet, first_guess=guess,
            attacker_upgrades=own_upgrades or {}, defender_upgrades=enemy_upgrades or {},
            # the field is the one of the port attacked; unknown, it is guessed from the city like the wall
            port_level=_guess_wall_level_from_city_level(city_level) if city_level else None,
        )
        return {"fleet": rec["recommended"] or guess, "can_win": bool(rec["can_win"])}
    except Exception:  # noqa: BLE001 - a blockade is never left without a fleet because the simulator failed
        logger.warning("Sea simulation failed for the blockade fleet; using the rule", exc_info=True)
        return {"fleet": guess, "can_win": None}


def _fleet_rule_for_blockade(
    own_fleet_pt: dict,
    enemy_fleet: dict[int, int] | None = None,
    enemy_upgrades: dict[int, dict] | None = None,
) -> dict:
    """O palpite de frota de antes do simulador.

    Regra:
    - toda unidade naval relevante: envia `ceil(enemy * 1.25) + supressão_upgrade`
    - a montagem respeita a linha naval do alvo e preenche usando a melhor
      frota disponível da mesma linha.
    """
    fleet_ids = _troops_dict_to_ids(own_fleet_pt)
    if not fleet_ids:
        return {}
    if not enemy_fleet:
        rec: dict[int, int] = {}
        for uid in (216, 225, 223, 211, 221, 212, 217, 210):
            have = fleet_ids.get(uid, 0)
            if have > 0:
                rec[uid] = min(have, 2)
                if sum(rec.values()) >= 2:
                    break
        return rec

    line_demand: dict[str, int] = {"front": 0, "ranged": 0, "bomb": 0}
    for uid, qty in (enemy_fleet or {}).items():
        uid = int(uid)
        qty = int(qty or 0)
        if qty <= 0:
            continue
        line = _classify_naval_line(uid)
        if not line:
            continue
        suppression = _naval_upgrade_suppression(enemy_upgrades, uid)
        demand = int(math.ceil(qty * 1.25)) + suppression
        line_demand[line] += max(0, demand)

    rec: dict[int, int] = {}
    remaining = {int(uid): int(qty or 0) for uid, qty in fleet_ids.items()}
    for line in ("front", "ranged", "bomb"):
        demand = int(line_demand.get(line, 0) or 0)
        if demand <= 0:
            continue
        for uid in _NAVAL_LINE_PREFERENCE[line]:
            have = remaining.get(uid, 0)
            if have <= 0:
                continue
            take = min(have, demand)
            if take <= 0:
                continue
            rec[uid] = rec.get(uid, 0) + take
            remaining[uid] = have - take
            demand -= take
            if demand <= 0:
                break
        # what the line's own ships could not cover goes to the front line
        for uid in _NAVAL_LINE_PREFERENCE["front"]:
            if demand <= 0:
                break
            take = min(remaining.get(uid, 0), demand)
            if take > 0:
                rec[uid] = rec.get(uid, 0) + take
                remaining[uid] -= take
                demand -= take
    return rec


# Inverso para mostrar nome
_ID_TO_NAME = {v: k for k, v in _NAME_TO_ID.items() if "Ariete" not in k or k == "Aríete"}
_ID_TO_NAME.update({
    301: "Fundeiro", 302: "Espadachim", 303: "Hoplita", 304: "Carabineiro",
    305: "Morteiro", 306: "Catapulta", 307: "Aríete", 308: "Gigante a Vapor",
    309: "Balão-Bombardeiro", 310: "Cozinheiro", 311: "Médico",
    312: "Girocóptero", 313: "Arqueiro", 315: "Lanceiro",
    # Navais
    210: "Trireme", 211: "Lança-Chamas", 212: "Submergível", 213: "Barco Balista",
    214: "Barco Catapulta", 215: "Barco Morteiro", 216: "Aríete a Vapor",
    217: "Lança-Foguetes", 218: "Lancha Rápida", 219: "Porta-balões", 220: "Reparador",
    223: "Pironavio",
})


def _choose_raid_account(target_city_id: str, target_owner_id: str, server_id: str, top_n: int = 5, enemy_intel: dict | None = None):
    """Escolhe contas elegíveis pra roubar.

    Filtros: tem mercantes + tropas frontline+siege, NÃO está em raid/blockade ativa pra esse alvo.
    Prioridade: conta que tem report mission 5 desse alvo (espionou).
    Retorna lista [{ga_id, ga_name, source_city_id, source_city_name, transporters, frontline, siege}]
    ordenada por score (melhor primeiro).
    """
    from apps.game.models import AccountSnapshot
    candidates = []
    # 20/12: the character, its lobby account and its agent enabled (a disabled lobby account was suggested)
    for ga in GameAccount.objects.filter(enabled_game_accounts(), server_id=server_id).select_related("raidpolicy"):
        snap = AccountSnapshot.objects.filter(game_account=ga).first()
        if not snap:
            continue
        # Skip se já tem raid/blockade ativa pra esse target_city_id
        movs = (snap.movements or {}).get("movement_details") or []
        in_raid = any(
            (m.get("target") or {}).get("cityId") == int(target_city_id or 0)
            and m.get("mission") in {"plunder", "blockade"}
            for m in movs
        )
        if in_raid:
            continue

        base = snap.base_snapshot or {}
        free_t = int(base.get("free_transporters") or 0)
        if free_t < 1:
            continue

        # Iterar cidades, pegar a que tem mais tropas frontline+siege
        cities = snap.cities or []
        military = snap.military or {}
        # by_city pode ser list ou dict
        _bc = military.get("by_city") if isinstance(military, dict) else None
        if isinstance(_bc, list):
            military_by_city = {str(x.get("city_id")): x for x in _bc if isinstance(x, dict)}
        elif isinstance(_bc, dict):
            military_by_city = _bc
        else:
            military_by_city = {}
        best = None
        for c in cities:
            if not isinstance(c, dict):
                continue
            cid = c.get("id")
            troops_holder = military_by_city.get(str(cid)) or military_by_city.get(cid) or {}
            if not isinstance(troops_holder, dict):
                continue
            troops = troops_holder.get("troops") or {}
            fleet  = troops_holder.get("fleet")  or {}
            frontline = sum(int(qty) for name, qty in troops.items() if str(name).lower() in _FRONTLINE_UNITS)
            siege = sum(int(qty) for name, qty in troops.items() if str(name).lower() in _SIEGE_UNITS)
            policy = getattr(ga, "raidpolicy", None)
            if policy:
                available = _troops_dict_to_ids(troops)
                if any(available.get(int(uid), 0) < qty for uid, qty in policy.units.items()):
                    continue
            elif frontline <= 0 or siege <= 0:
                continue

            # Meus upgrades vêm de base_snapshot.unit_improvements
            own_upgrades = (snap.base_snapshot or {}).get("unit_improvements") or {}
            # Normalizar keys pra int
            own_upgrades = {int(k): v for k, v in own_upgrades.items() if str(k).isdigit()}

            # Simulação de combate (se temos intel do inimigo)
            sim = None
            recommended = None
            recommended_fleet = None
            fleet_can_win = None
            if enemy_intel and enemy_intel.get("enemy_units"):
                sim = _simulate_attack(troops, enemy_intel, own_upgrades)
                if sim.get("winner") != "attacker":
                    continue  # pula cidade que não vence
                recommended = _recommend_units(troops, enemy_intel, own_upgrades)
            if enemy_intel and enemy_intel.get("needs_blockade"):
                plan = _blockade_plan(
                    fleet,
                    enemy_fleet=enemy_intel.get("enemy_fleet") or {},
                    enemy_upgrades=enemy_intel.get("enemy_upgrades") or {},
                    own_upgrades=own_upgrades,
                    city_level=enemy_intel.get("city_level"),
                )
                recommended_fleet, fleet_can_win = plan["fleet"], plan["can_win"]

            # Score = sobrevivência atacante após combate (mais alto = melhor)
            if sim:
                score = sim.get("attacker_survivors_pct", 0) * 1000
            else:
                score = frontline + siege * 2
            if best is None or score > best["score"]:
                best = {
                    "city_id": str(cid),
                    "city_name": c.get("name", ""),
                    "frontline": frontline,
                    "siege": siege,
                    "score": score,
                    "sim": sim,
                    "recommended": recommended,
                    "recommended_fleet": recommended_fleet,
                    "fleet_can_win": fleet_can_win,
                }
        if not best:
            continue

        # Bônus: conta que espionou esse alvo
        has_report = SpyReport.objects.filter(
            target_city_id=target_city_id, mission_id=5, game_account=ga,
        ).exists()
        score_total = best["score"] + (100000 if has_report else 0) + free_t

        candidates.append({
            "ga_id": str(ga.id),
            "ga_name": ga.name or ga.server_id,
            "source_city_id": best["city_id"],
            "source_city_name": best["city_name"],
            "transporters": free_t,
            # N-347: cargo of one merchant ship of this account, with the Workshop's levels
            "ship_capacity": ship_capacity(snap.base_snapshot or {})["merchant"],
            "frontline": best["frontline"],
            "siege": best["siege"],
            "has_spied": has_report,
            "sim": best.get("sim"),
            "recommended": best.get("recommended"),
            "recommended_fleet": best.get("recommended_fleet"),
            "fleet_can_win": best.get("fleet_can_win"),
            "_score": score_total,
        })

    candidates.sort(key=lambda c: -c["_score"])
    return candidates[:top_n]


def _already_raiding_target(target_city_id: str, server_id: str) -> bool:
    """Retorna True se qualquer conta do server já tem raid/blockade ativo pra esse target.

    Lê snapshot.movements.movement_details (populado pelo ac=13). Considera ativo
    quando há `mission ∈ {plunder, blockade, occupy}` com target.cityId == target.
    """
    from apps.game.models import AccountSnapshot
    try:
        target_int = int(target_city_id)
    except (TypeError, ValueError):
        return False
    for snap in AccountSnapshot.objects.filter(game_account__server_id=server_id):
        movs = (snap.movements or {}).get("movement_details") or []
        if not isinstance(movs, list):
            continue
        for m in movs:
            if not isinstance(m, dict):
                continue
            mission = m.get("mission") or ""
            tgt = m.get("target") or {}
            if mission in {"plunder", "blockade", "occupy"} and tgt.get("cityId") == target_int:
                return True
    return False


def _stale_game_accounts(server_id: str, max_age_minutes: int = 60) -> list[str]:
    """Retorna ga_ids cujo AccountSnapshot está velho ou inexistente."""
    from apps.game.models import AccountSnapshot
    cutoff = timezone.now() - timedelta(minutes=max_age_minutes)
    stale = []
    # 20/12: the character, its lobby account and its agent enabled (a disabled lobby account was suggested)
    for ga in GameAccount.objects.filter(enabled_game_accounts(), server_id=server_id):
        snap = AccountSnapshot.objects.filter(game_account=ga).first()
        if not snap or (snap.updated_at and snap.updated_at < cutoff):
            stale.append(str(ga.id))
    return stale


def _parse_resources_from_data(data_json: dict) -> dict[str, int]:
    """Extract resource amounts from spy report data_json."""
    resources: dict[str, int] = {}
    # Format 1: direct lowercase keys (current parser output: wood, wine, marble, crystal, sulfur)
    for k in ("wood", "wine", "marble", "crystal", "glass", "sulfur"):
        if k in data_json:
            try:
                resources[k] = int(data_json[k])
            except (ValueError, TypeError):
                pass
    # Format 2: nested stocks/resources dict with localized names
    stocks = data_json.get("stocks") or data_json.get("resources") or {}
    if isinstance(stocks, dict):
        for name, val in stocks.items():
            key = _RESOURCE_NAMES.get(str(name).strip())
            if key and key not in resources:
                raw = str(val).replace(".", "").replace(",", "").strip()
                try:
                    resources[key] = int(raw)
                except ValueError:
                    pass
    # Format 3: localized names at root level
    for name, key in _RESOURCE_NAMES.items():
        if name in data_json and key not in resources:
            raw = str(data_json[name]).replace(".", "").replace(",", "").strip()
            try:
                resources[key] = int(raw)
            except ValueError:
                pass
    return resources


def _parse_troops_from_data(data_json: dict) -> dict[str, int]:
    """Extract troop counts {unit_name: qty} from spy report data_json."""
    troops: dict[str, int] = {}
    raw = data_json.get("troops") or data_json.get("army") or {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                troops[str(int(k))] = int(v)
            except (ValueError, TypeError):
                pass
        if troops:
            return troops

    # Format 1 (mission 7 — Observar tropas/frotas): troops_data = [{category, units: [{name, count}]}]
    td = data_json.get("troops_data")
    if isinstance(td, list):
        for cat in td:
            if not isinstance(cat, dict):
                continue
            for u in (cat.get("units") or []):
                if not isinstance(u, dict):
                    continue
                uid = u.get("unit_id")
                cnt = u.get("count") or 0
                if uid and int(cnt) > 0:
                    key = str(int(uid))
                    troops[key] = troops.get(key, 0) + int(cnt)
                    continue
                name = str(u.get("name") or "").strip()
                if name and int(cnt) > 0:
                    troops[name] = troops.get(name, 0) + int(cnt)
        return troops
    return troops


def _dots(value) -> str:
    try:
        return f"{int(value):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(value or "")


def _raid_alert_variables(*, report, target_name, target_owner, xy, total, resources, troops, enemy_intel, top,
                          eta_text, origin_block) -> dict:
    """N-104: the rich target notice as variables, so its Telegram template can be edited piece by piece."""
    from django.utils import timezone as _tz

    from apps.combat.services.report_parser import unit_name

    names = {"wood": ("🪵", "Madeira"), "wine": ("🍷", "Vinho"), "marble": ("🏛️", "Mármore"),
             "crystal": ("💎", "Cristal"), "glass": ("💎", "Cristal"), "sulfur": ("💛", "Enxofre")}
    resource_lines = "\n".join(f"  {names.get(k, ('•', k))[0]} {names.get(k, ('•', k))[1]}: {_dots(v)}"
                               for k, v in (resources or {}).items() if int(v or 0) > 0)
    defense = "\n".join(f"  {_dots(q)}× {unit_name(uid)}"
                        for uid, q in sorted((troops or {}).items(), key=lambda item: -int(item[1] or 0))) or "  sem tropas"
    port = (enemy_intel or {}).get("enemy_fleet") or {}
    port_fleet = "\n".join(f"  {_dots(q)}× {_ID_TO_NAME.get(int(uid), str(uid))}"
                           for uid, q in sorted(port.items(), key=lambda item: -int(item[1] or 0))) or "  sem navios"
    ally = ""
    try:
        from apps.worldintel.models import WorldDumpPlayer

        player = (WorldDumpPlayer.objects.filter(owner_id=report.target_owner_id).order_by("-dump__captured_at").first()
                  if report.target_owner_id else None)
        ally = f"[{player.ally_tag}]" if player and player.ally_tag else ""
    except Exception:  # noqa: BLE001 - the notice goes out without the alliance
        pass
    spied_at = _tz.localtime(report.created_at).strftime("%d/%m %H:%M") if getattr(report, "created_at", None) else ""
    sim = (top or {}).get("sim") or {}
    verdict = (f"✅ Vitória em {sim.get('rounds', 0)} rounds, sobrevive {sim.get('attacker_survivors_pct', 0):.0f}%"
               if sim else "")
    troops_to_send = ", ".join(f"{q}× {_ID_TO_NAME.get(uid, str(uid))}" for uid, q in ((top or {}).get("recommended") or {}).items())
    if (top or {}).get("fleet_can_win") is False:
        fleet_to_send = f"⚠️ Frota insuficiente para vencer a frota do porto ({_dots(sum(int(q or 0) for q in port.values()))} navios)"
    else:
        fleet_to_send = ", ".join(f"{q}× {_ID_TO_NAME.get(uid, str(uid))}" for uid, q in ((top or {}).get("recommended_fleet") or {}).items())
    return {
        "target_city": target_name,
        "coords": xy,
        "target_player": target_owner,
        "ally": ally,
        "city_level": (enemy_intel or {}).get("city_level") or "",
        "wall_level": (enemy_intel or {}).get("wall_level") or "",
        "spied_at": spied_at,
        "total": _dots(total),
        "resources": resource_lines,
        "defense": defense,
        "port_fleet": port_fleet,
        "raid_city": (top or {}).get("source_city_name", ""),
        "raid_account": (top or {}).get("ga_name", ""),
        "transporters": (top or {}).get("transporters", ""),
        "eta": eta_text,
        "verdict": verdict,
        "troops_to_send": troops_to_send,
        "fleet_to_send": fleet_to_send,
        "suggestion": origin_block,
    }


class ScanRaidAlertsView(APIView):
    """POST /api/agent/espionage/scan-raid-alerts/

    Varre todos reports mission 5 (Inspecionar armazém) válidos do server,
    e dispara alertas Telegram para cidades acima do threshold que ainda não
    foram alertadas (ou foram alertadas mas chegou report novo).

    Botão "Ignorar" do Telegram marca report_id atual como ignorado — próximo
    report novo (id diferente) volta a alertar.

    Payload:
        game_account_id   str (required)  — ga que está disparando
        threshold         int (default 50000)
        raid_source_city  str (optional)  — usado no body do alerta
        raid_transporters int (optional)
        raid_max_trips    int (default 5)
        intel_ttl_hours   int (default 24)
    Returns: {"checked": N, "alerted": N, "skipped": N}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from datetime import timedelta
        from django.utils import timezone

        from apps.accounts.models import GameAccount
        from apps.espionage.models import RaidAlertSent
        from apps.telegram.services.notifications import notify

        ga_id     = str(request.data.get("game_account_id") or "").strip()
        threshold = int(request.data.get("threshold") or 50000)
        raid_source_city  = str(request.data.get("raid_source_city") or "").strip()
        raid_transporters = int(request.data.get("raid_transporters") or 0)
        raid_max_trips    = int(request.data.get("raid_max_trips") or 5)
        ttl_hours = int(request.data.get("intel_ttl_hours") or 24)

        if not ga_id:
            return Response({"error": "game_account_id required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            ga = GameAccount.objects.get(pk=ga_id)
        except GameAccount.DoesNotExist:
            return Response({"error": "GameAccount not found."}, status=status.HTTP_404_NOT_FOUND)

        cutoff = timezone.now() - timedelta(hours=ttl_hours)

        # Coletar reports mais recentes por (target_city_id, mission_id) — server scope.
        # Missão 26 é player-scope: vale qualquer cidade do mesmo owner.
        reports_qs = (
            SpyReport.objects
            .filter(
                mission_id__in=[5, 6, 26],
                created_at__gte=cutoff,
                game_account__server_id=ga.server_id,
                game_account__account__organization=ga.account.organization,
            )
            .order_by("target_city_id", "mission_id", "-created_at")
        )

        latest_by_city: dict[str, dict] = {}  # {city_id: {5: report, 6: report, ...}}
        latest_m26_by_owner: dict[str, "SpyReport"] = {}  # missão 26 mais recente por owner_id
        latest_m26_by_owner_name: dict[str, "SpyReport"] = {}  # fallback legado por owner name
        for r in reports_qs:
            cid = r.target_city_id
            if not cid:
                continue
            slot = latest_by_city.setdefault(cid, {})
            if r.mission_id not in slot:
                slot[r.mission_id] = r
            if r.mission_id == 26 and r.target_owner_id and r.target_owner_id not in latest_m26_by_owner:
                latest_m26_by_owner[r.target_owner_id] = r
            owner_name_key = (r.target_owner or "").strip().casefold()
            if r.mission_id == 26 and owner_name_key and owner_name_key not in latest_m26_by_owner_name:
                latest_m26_by_owner_name[owner_name_key] = r

        # Para cada cidade com 5+6, anexar mission 26 do mesmo owner (player-scope)
        for cid, slot in latest_by_city.items():
            if 26 not in slot:
                report5 = slot.get(5)
                owner_id = (report5.target_owner_id if report5 else "")
                owner_name = ((report5.target_owner if report5 else "") or "").strip().casefold()
                if owner_id and owner_id in latest_m26_by_owner:
                    slot[26] = latest_m26_by_owner[owner_id]
                elif owner_name and owner_name in latest_m26_by_owner_name:
                    slot[26] = latest_m26_by_owner_name[owner_name]

        # Exige TODAS: mission 5 (recursos) + 6 (guarnição) + 26 (invenções)
        complete_cities = {cid: m for cid, m in latest_by_city.items() if 5 in m and 6 in m and 26 in m}
        from apps.espionage.services.garrison import adjusted_garrisons
        defenses = adjusted_garrisons(ga.account.organization, ga.server_id,
                                      {cid: m[6] for cid, m in complete_cities.items()})
        from apps.espionage.services.loot import looted_since, remaining

        loot = looted_since(ga.account.organization, ga.server_id, {cid: m[5] for cid, m in complete_cities.items()})

        checked = 0
        alerted = 0
        skipped = 0
        refresh_needed: list[dict] = []
        # N-175, N-412: no rich target alert for a possible multi account or a friend; N-428: nor for who is on vacation
        from apps.worldintel.services.marks import is_marked, off_limits

        from apps.worldintel.services.vacation import on_vacation

        skip = off_limits(ga.account.organization, ga.server_id)
        away = on_vacation(ga.account.organization, ga.server_id, complete_cities)

        for cid, missions in complete_cities.items():
            checked += 1
            report_res = missions[5]   # mission 5 — recursos
            if cid in away or is_marked(report_res.target_owner_id, report_res.target_owner, skip):
                skipped += 1
                continue
            report_grn = missions[6]   # mission 6 — guarnição militar
            report_upg = missions[26]  # mission 26 — invenções/upgrades (player-scope)
            data_res = report_res.data_json or {}
            data_grn, changes = defenses[cid]
            resources = remaining(data_res, loot.get(cid))     # N-417: what our raids since the reading left
            troops = _parse_troops_from_data(data_grn or {})
            if not troops and not changes:
                troops = _parse_troops_from_data(data_res)
            total_res = sum(resources.values())
            if total_res < threshold:
                skipped += 1
                continue

            # Combina os ids dos 3 reports — qualquer um novo gera novo alerta
            combined_report_id = f"{report_res.report_id}+{report_grn.report_id}+{report_upg.report_id}"
            report = report_res  # usado para fields gerais (name, owner, etc.)

            ras, _ = RaidAlertSent.objects.get_or_create(
                game_account=ga,
                target_city_id=cid,
            )
            if ras.last_report_id == combined_report_id or ras.ignored_report_id == combined_report_id:
                skipped += 1
                continue
            report_id = combined_report_id

            # ── Antes do alerta, garantir dados frescos ─────────────────────
            # Se ainda não disparou refresh pra esse alvo nesse ciclo, pede ao
            # WorldSpy pra spawnar ac=2 + ac=13 em TODAS contas. Próximo ciclo
            # (snapshots atualizados) escolhe conta e envia Telegram.
            all_gas = list(
                GameAccount.objects
                .filter(enabled_game_accounts(), server_id=ga.server_id)
                .values_list("id", flat=True)
            )
            if not ras.pending_since:
                ras.pending_since = timezone.now()
                ras.save(update_fields=["pending_since", "updated_at"])
                refresh_needed.append({
                    "target_city_id": cid,
                    "stale_game_account_ids": [str(g) for g in all_gas],
                })
                continue
            # pending_since velho (>30min) → re-spawna refresh (jobs perdidos?)
            if (timezone.now() - ras.pending_since).total_seconds() > 1800:
                ras.pending_since = timezone.now()
                ras.save(update_fields=["pending_since", "updated_at"])
                refresh_needed.append({
                    "target_city_id": cid,
                    "stale_game_account_ids": [str(g) for g in all_gas],
                })
                continue

            # Já tem raid/blockade ativo pra esse alvo? Pula sem alertar.
            if _already_raiding_target(cid, ga.server_id):
                skipped += 1
                continue

            # Todos snapshots frescos — escolher conta com base na simulação
            target_owner_id = report.target_owner_id or ""
            enemy_intel = _parse_enemy_intel(cid, target_owner_id, ga.server_id, report.target_owner or "", organization=ga.account.organization)
            choices = _choose_raid_account(cid, target_owner_id, ga.server_id, top_n=5, enemy_intel=enemy_intel)
            top = choices[0] if choices else None

            target_name  = report.target_city_name or cid
            target_owner = report.target_owner or "?"
            # Resolve island_id via dump
            island_id = ""
            try:
                from apps.worldintel.models import WorldDumpCity
                wdc = (WorldDumpCity.objects
                       .filter(game_city_id=cid, dump__game_account__server_id=ga.server_id)
                       .select_related("island")
                       .order_by("-dump__captured_at")
                       .first())
                if wdc and wdc.island:
                    island_id = wdc.island.island_id
            except Exception:
                pass
            _emoji = {"wood": "🪵", "wine": "🍷", "marble": "🏛️", "crystal": "💎", "glass": "💎", "sulfur": "💛"}
            _names = {"wood": "Madeira", "wine": "Vinho", "marble": "Mármore", "crystal": "Cristal", "glass": "Cristal", "sulfur": "Enxofre"}
            res_lines = "\n".join(
                f"  {_emoji.get(k,'•')} {_names.get(k,k)}: {v:,}"
                for k, v in resources.items() if v > 0
            )
            xy = f"[{report.target_x}:{report.target_y}]" if report.target_x is not None else ""
            land_troops = {uid: qty for uid, qty in (troops or {}).items() if str(uid).isdigit() and int(uid) >= 300}
            if land_troops:
                from apps.combat.services.report_parser import unit_name  # N-156: the name, not the game's id

                # the ships of the port are shown below, under the fleet
                troops_lines = "\n".join(
                    f"  {qty}× {unit_name(uid)}"
                    for uid, qty in sorted(land_troops.items(), key=lambda item: -int(item[1] or 0))
                )
                defense_block = f"⚔️ Defesa:\n{troops_lines}"
            else:
                defense_block = "⚔️ Defesa: sem tropas"
            port_fleet = (enemy_intel or {}).get("enemy_fleet") or {}
            if port_fleet:
                # N-156: the fleet in the port, so the blockade suggestion can be judged
                fleet_lines = "\n".join(
                    f"  {qty}× {_ID_TO_NAME.get(int(uid), str(uid))}"
                    for uid, qty in sorted(port_fleet.items(), key=lambda item: -int(item[1] or 0))
                )
                defense_block += f"\n⚓ Frota no porto:\n{fleet_lines}"

            # Bloco de sugestão da conta escolhida + ETA (N-172: a conta do jogo, pela unidade mais lenta)
            def _eta_text(choice) -> str:
                from apps.game.models import AccountSnapshot

                from ..services import travel

                if report.target_x is None or report.target_y is None:
                    return "?"
                snap = AccountSnapshot.objects.filter(game_account_id=choice["ga_id"]).only("cities").first()
                source = next((c for c in ((snap.cities if snap else None) or [])
                               if str(c.get("id")) == str(choice["source_city_id"]) and c.get("x") is not None), None)
                if source is None:
                    return "?"
                distance = travel.island_distance((int(source["x"]), int(source["y"])), (report.target_x, report.target_y))
                archive = travel.archive_level(source)
                text = f"~{travel.human(travel.troops_journey(distance, (choice.get('recommended') or {}).keys(), archive))} (tropas)"
                fleet = (choice.get("recommended_fleet") or {}).keys()
                if fleet and choice.get("fleet_can_win") is not False:
                    text += f" · ~{travel.human(travel.fleet_journey(distance, fleet, archive))} (frota)"
                return text

            if top:
                eta_text = _eta_text(top)
                sim = top.get("sim") or {}
                if sim:
                    rounds = sim.get("rounds", 0)
                    pct = sim.get("attacker_survivors_pct", 0)
                    field = sim.get("field_level", 1)
                    losses_total = sum((sim.get("attacker_losses") or {}).values())
                    win_text = (f"\n  ✅ Vitória em {rounds} rounds | sobrevive {pct:.0f}% "
                                f"| perdas: {losses_total} | campo CM≥{field}")
                elif enemy_intel.get("enemy_units") == {} and 6 in missions and 26 in missions:
                    win_text = "\n  ℹ️ Intel completa; sem tropas detectadas para simulação"
                else:
                    win_text = "\n  ⚠️ Intel parcial; combate não simulado"
                rec_units = top.get("recommended") or {}
                if rec_units:
                    rec_lines = ", ".join(
                        f"{qty}× {_ID_TO_NAME.get(uid, str(uid))}"
                        for uid, qty in rec_units.items()
                    )
                    troops_text = f"\n🗡️ Tropas a enviar: {rec_lines}"
                else:
                    troops_text = ""
                rec_fleet = top.get("recommended_fleet") or {}
                port_ships = sum(int(q or 0) for q in ((enemy_intel or {}).get("enemy_fleet") or {}).values())
                if top.get("fleet_can_win") is False:
                    # N-156: our fleet does not beat the port's; a fleet that loses is not suggested
                    troops_text += (f"\n⚠️ Frota insuficiente para vencer a frota do porto "
                                    f"({port_ships:,} navios)".replace(",", "."))
                elif rec_fleet:
                    fleet_lines = ", ".join(
                        f"{qty}× {_ID_TO_NAME.get(uid, str(uid))}"
                        for uid, qty in rec_fleet.items()
                    )
                    verdict = " ✅ vence a frota do porto" if top.get("fleet_can_win") else ""
                    troops_text += f"\n⚓ Frota p/ bloquear porto: {fleet_lines}{verdict}"
                origin_block = (
                    f"🚢 Sugestão: {top['source_city_name']} ({top['ga_name']})\n"
                    f"  Mercantes: {min(top['transporters'], -(-total_res // (top.get('ship_capacity') or 500)))} para o saque "
                    f"(de {top['transporters']} livres) | Frontline: {top['frontline']} | Cerco: {top['siege']}\n"
                    f"  Viagem estimada: {eta_text}"
                    f"{win_text}"
                    f"{troops_text}"
                )
            else:
                origin_block = "⚠️ Nenhuma conta vence esse alvo (ou todas em raid/sem mercantes)"

            title = f"🏴‍☠️ Alvo rico: {target_name} {xy} ({target_owner})"
            body  = (
                f"{title}\n\n"
                f"💎 Total: {total_res:,}\n{res_lines}\n\n"
                f"{defense_block}\n\n"
                f"{origin_block}"
            )
            raid_vars = _raid_alert_variables(
                report=report, target_name=target_name, target_owner=target_owner, xy=xy, total=total_res,
                resources=resources, troops=troops, enemy_intel=enemy_intel, top=top, eta_text=eta_text if top else "",
                origin_block=origin_block,
            )

            buttons: list[list[dict]] = []
            if top:
                raid_cb = f"raid_now:{cid}:{island_id}:{top['ga_id']}:{top['source_city_id']}"
                buttons.append([{"text": f"🏴 Roubar com {top['source_city_name']}", "callback_data": raid_cb}])
            # Overrides — até 4 outras opções
            for alt in choices[1:5]:
                cb = f"raid_now:{cid}:{island_id}:{alt['ga_id']}:{alt['source_city_id']}"
                buttons.append([{"text": f"↪ {alt['source_city_name']} ({alt['ga_name']})", "callback_data": cb}])
            buttons.append([{"text": "❌ Ignorar", "callback_data": f"raid_skip:{cid}:{report_id}"}])
            reply_markup = {"inline_keyboard": buttons}

            ok = notify(
                event_key="raid_alert",
                game_account=ga,
                title=title,
                body=body,
                reply_markup=reply_markup,
                metadata={
                    "target_city_id": cid,
                    "report_id":      report_id,
                    "total_resources": total_res,
                },
                **raid_vars,
            )
            if ok:
                ras.last_report_id = report_id
                ras.last_alerted_at = timezone.now()
                ras.pending_since = None
                ras.save(update_fields=["last_report_id", "last_alerted_at", "pending_since", "updated_at"])
                alerted += 1
            else:
                skipped += 1

        return Response({
            "checked": checked,
            "alerted": alerted,
            "skipped": skipped,
            "refresh_needed": refresh_needed,
        })


class MissionsCoveredView(APIView):
    """GET /api/agent/espionage/missions-covered/

    Returns missions that already have a valid recent report for the given
    target. City-scope missions match by target_city_id; player-scope missions
    (3,7,10,21,24,25,26,27) match by target_owner_id (any city of the player).

    Params:
        target_city_id  required
        target_owner_id required for player-scope coverage
        game_account_id optional — scope by server
        intel_ttl_hours optional — default from AppSetting (24h)
    Returns: {"covered": [int, ...]}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    PLAYER_SCOPE = {3, 7, 10, 21, 24, 25, 26, 27}

    def get(self, request):
        target_city_id  = request.query_params.get("target_city_id", "").strip()
        target_owner_id = request.query_params.get("target_owner_id", "").strip()
        target_owner    = request.query_params.get("target_owner", "").strip()
        ga_id           = request.query_params.get("game_account_id", "").strip()
        try:
            ttl_hours = int(request.query_params.get("intel_ttl_hours") or 0)
        except Exception:
            ttl_hours = 0

        if not target_city_id and not target_owner_id:
            return Response({"covered": []})

        if not ttl_hours:
            try:
                from apps.settings_app.models import AppSetting
                ttl_hours = int(AppSetting.objects.get(key="spy_intel_ttl_hours").value)
            except Exception:
                ttl_hours = 24

        from django.utils import timezone
        from datetime import timedelta
        cutoff = timezone.now() - timedelta(hours=ttl_hours)

        # Server scope
        server_id = ""
        known = SpyReport.objects.all()
        if ga_id:
            try:
                from apps.accounts.models import GameAccount
                from apps.espionage.services.sharing import readings

                ga = GameAccount.objects.get(pk=ga_id)
                known = readings(ga.account.organization, ga.server_id)
                server_id = ga.server_id
            except Exception:
                pass

        covered: set[int] = set()
        # City-scope: same city only
        city_qs = known.filter(
            target_city_id=target_city_id,
            created_at__gte=cutoff,
            result_status__icontains="sucess",
        )
        for mid in city_qs.values_list("mission_id", flat=True).distinct():
            if mid: covered.add(int(mid))

        # Player-scope: any city of the same owner
        if target_owner_id or target_owner:
            owner_qs = known.filter(
                created_at__gte=cutoff,
                result_status__icontains="sucess",
                mission_id__in=self.PLAYER_SCOPE,
            )
            if target_owner_id and target_owner:
                owner_qs = owner_qs.filter(Q(target_owner_id=target_owner_id) | Q(target_owner__iexact=target_owner))
            elif target_owner_id:
                owner_qs = owner_qs.filter(target_owner_id=target_owner_id)
            else:
                owner_qs = owner_qs.filter(target_owner__iexact=target_owner)
            for mid in owner_qs.values_list("mission_id", flat=True).distinct():
                if mid: covered.add(int(mid))

        return Response({"covered": sorted(covered)})


class SpyIntelView(APIView):
    """GET /api/agent/espionage/intel/?target_city_id=X&game_account_id=Y

    Returns consolidated intel for target city from the latest valid spy reports.
    {
        "resources": {"wood": N, ...},
        "troops":    {"315": 4},
        "fleet":     {},
        "wall_level": 1,
        "last_updated": "ISO datetime",
        "remaining":  {"wood": N, ...},   # N-417: resources minus the organization's raids since that reading
    }
    Returns {} if no intel found.
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        target_city_id = request.query_params.get("target_city_id", "").strip()
        ga_id          = request.query_params.get("game_account_id", "").strip()

        if not target_city_id:
            return Response({"error": "target_city_id required."}, status=status.HTTP_400_BAD_REQUEST)

        # Scope reports to the same server as the caller's game_account, NOT just
        # the same game_account — spy reports can come from any safehouse in the
        # multi-account config and consolidated intel is shared across them.
        server_id = ""
        ga = None
        if ga_id:
            try:
                from apps.accounts.models import GameAccount
                ga = GameAccount.objects.get(pk=ga_id)
                server_id = ga.server_id
            except Exception:
                pass

        from apps.espionage.services.sharing import readings

        known = readings(ga.account.organization, server_id) if server_id else SpyReport.objects.all()
        qs = known.filter(
            target_city_id=target_city_id,
            result_status__icontains="sucess",  # only successful reports
        ).order_by("-created_at")

        # Also include reports without explicit result_status filter as fallback
        if not qs.exists():
            qs = known.filter(target_city_id=target_city_id).order_by("-created_at")

        if not qs.exists():
            return Response({})

        resources: dict[str, int] = {}
        left:      dict[str, int] = {}
        troops:    dict[str, int] = {}
        fleet:     dict[str, int] = {}
        city_level = 1
        wall_level = 15
        try:
            from apps.worldintel.models import WorldDumpCity
            if server_id:
                wdc = (WorldDumpCity.objects
                       .filter(game_city_id=target_city_id, dump__game_account__server_id=server_id)
                       .order_by("-dump__captured_at").first())
                if wdc and wdc.level:
                    city_level = int(wdc.level)
        except Exception:
            pass
        wall_level = _guess_wall_level_from_city_level(city_level)
        try:
            from apps.combat.services.intel import known_wall_level

            wall_level = known_wall_level(server_id, target_city_id) or wall_level     # N-112: seen in a combat there
        except Exception:  # noqa: BLE001
            pass
        last_updated = None

        resources_at = None  # A more recent garrison report must not refresh old stock.
        # Consolidate from most recent reports per mission
        seen_missions: set[int | None] = set()
        for report in qs[:20]:
            mid = report.mission_id
            if mid in seen_missions:
                continue
            seen_missions.add(mid)

            data = report.data_json or {}
            if mid == 6 and ga:
                from apps.espionage.services.garrison import adjusted_garrisons
                data, _ = adjusted_garrisons(ga.account.organization, server_id, {target_city_id: report})[target_city_id]
                data = data or {}
            if not last_updated or report.created_at > last_updated:
                last_updated = report.created_at

            parsed_res = _parse_resources_from_data(data)
            if parsed_res and not resources:
                resources = parsed_res
                resources_at = report.created_at.timestamp()
                if ga:
                    from apps.espionage.services.loot import looted_since, remaining
                    left = remaining(data, looted_since(ga.account.organization, server_id,
                                                        {target_city_id: report}).get(target_city_id))

            parsed_troops = _parse_troops_from_data(data)
            if parsed_troops and not troops:
                troops = parsed_troops

            # Wall level from data_json if present
            if "wall_level" in data:
                try:
                    wall_level = int(data["wall_level"])
                except (TypeError, ValueError):
                    pass

        return Response({
            "resources":    resources,
            "troops":       troops,
            "fleet":        fleet,
            "wall_level":   wall_level,
            "last_updated": last_updated.isoformat() if last_updated else None,
            "resources_at": resources_at,
            **({"remaining": left} if left else {}),
        })


class SpyReportsSaveView(APIView):
    """
    POST /api/agent/espionage/reports/

    Upserta relatórios de espionagem vindos do runner.
    Retorna: {"saved": N, "new_count": N}
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        serializer = SpyReportsSaveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            ga = GameAccount.objects.get(pk=data["game_account_id"])
        except GameAccount.DoesNotExist:
            return Response({"error": "GameAccount not found."}, status=status.HTTP_404_NOT_FOUND)

        # Job que coletou (opcional, pra linkar no histórico)
        from apps.jobs.models import Job as JobModel
        created_by_job = None
        action_job = None
        job_id_raw = data.get("job_id") or request.data.get("job_id")
        if job_id_raw:
            try:
                created_by_job = JobModel.objects.filter(pk=str(job_id_raw)).first()
            except Exception:
                created_by_job = None
        action_job_id_raw = data.get("action_job_id") or request.data.get("action_job_id")
        if action_job_id_raw:
            try:
                action_job = JobModel.objects.filter(pk=str(action_job_id_raw)).first()
            except Exception:
                action_job = None

        saved = 0
        new_count = 0

        for report_data in data["reports"]:
            defaults = {
                "game_account": ga,
                "created_by_job": created_by_job,
                "action_job": action_job,
                "source_city_id": report_data.get("source_city_id") or "",
                "target_city_id": report_data.get("target_city_id") or "",
                "target_city_name": report_data.get("target_city_name") or "",
                "target_x": report_data.get("target_x"),
                "target_y": report_data.get("target_y"),
                "target_owner": report_data.get("target_owner") or "",
                "target_owner_id": report_data.get("target_owner_id") or "",
                "mission_id": report_data.get("mission_id"),
                "mission_name": report_data.get("mission_name") or "",
                "subject": report_data.get("subject") or "",
                "status": report_data.get("status") or "",
                "result_status": report_data.get("result_status") or "",
                "agents_sent": report_data.get("agents_sent") or 0,
                "agents_lost": report_data.get("agents_lost") or 0,
                "decoys_sent": report_data.get("decoys_sent") or 0,
                "decoys_lost": report_data.get("decoys_lost") or 0,
                "report_html": report_data.get("report_html") or "",
                "report_text": report_data.get("report_text") or "",
                "data_json": report_data.get("data_json") or {},
                "date_str": report_data.get("date_str") or "",
                "is_read": report_data.get("is_read") or False,
            }

            obj, created = SpyReport.objects.get_or_create(
                report_id=report_data["report_id"],
                defaults=defaults,
            )

            if not created:
                for field, value in defaults.items():
                    if field == "action_job" and obj.action_job_id:
                        continue
                    setattr(obj, field, value)
                update_fields = [
                    field for field in defaults.keys()
                    if field != "action_job" or not obj.action_job_id
                ] + ["updated_at"]
                obj.save(update_fields=update_fields)
            else:
                new_count += 1

            # N-163: validity by mission (and by stock for the warehouse), counted from the first save
            from apps.espionage.services.validity import expires_at_for

            expiry = expires_at_for(obj)
            if obj.expires_at != expiry:
                SpyReport.objects.filter(pk=obj.pk).update(expires_at=expiry)
                obj.expires_at = expiry

            saved += 1

        if new_count:
            from time import time_ns
            from django.core.cache import cache
            from apps.worldintel.views import _targets_version_key
            cache.set(_targets_version_key(ga.account.organization), time_ns(), 24 * 3600)
            from apps.espionage.services.sharing import news

            news(ga.account.organization)
        logger.info(
            "SpyReports: %d salvos (%d novos) para GA %s", saved, new_count, ga.pk
        )
        return Response(
            {"saved": saved, "new_count": new_count},
            status=status.HTTP_200_OK,
        )


class SafehouseReadingView(APIView):
    """N-377: POST /api/agent/espionage/safehouse/ -- what one hideout showed (every spy group of that city).

    Payload: {game_account_id, city_id, city_name, groups: [{owner, city_name, target_city_id, count_in_use,
    is_waiting, is_travelling, is_returning, return_timestamp}]}. Keeps "since" (first time a group was seen
    stationed in that city), then lets the interaction rule close what nothing links any more.
    """
    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    KEYS = ("owner", "city_name", "target_city_id", "count_in_use", "is_waiting", "is_travelling", "is_returning", "return_timestamp")

    def post(self, request):
        from apps.diplomacy import interactions
        from apps.espionage.models import SafehouseReading

        data = request.data if isinstance(request.data, dict) else {}
        ga = (GameAccount._base_manager.filter(account__node_id=request.agent_node_id, pk=str(data.get("game_account_id") or ""))
              .select_related("account").first())
        city_id = str(data.get("city_id") or "").strip()
        groups_in = data.get("groups")
        if ga is None or not city_id or not isinstance(groups_in, list):
            return Response({"error": "game_account_id, city_id and groups required."}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        previous = SafehouseReading._base_manager.filter(game_account=ga, city_id=city_id).first()
        before = {str(g.get("target_city_id") or ""): g.get("since") for g in (previous.groups if previous else []) or []
                  if isinstance(g, dict) and g.get("is_waiting") and g.get("since")}
        groups = []
        for g in groups_in[:200]:
            if not isinstance(g, dict):
                continue
            item = {k: g.get(k) for k in self.KEYS}
            item["owner"] = str(item["owner"] or "")[:128]
            item["city_name"] = str(item["city_name"] or "")[:128]
            item["target_city_id"] = str(item["target_city_id"] or "")[:32]
            if item["is_waiting"]:
                item["since"] = before.get(item["target_city_id"]) or now.isoformat()
            groups.append(item)
        city_name = str(data.get("city_name") or "").strip()
        if not city_name:
            from apps.game.models import AccountSnapshot
            snap = AccountSnapshot._base_manager.filter(game_account=ga).only("cities").first()
            city_name = next((str(c.get("name") or "") for c in ((snap.cities if snap else None) or [])
                              if isinstance(c, dict) and str(c.get("id")) == city_id), "")
        SafehouseReading._base_manager.update_or_create(
            game_account=ga, city_id=city_id,
            defaults={"city_name": city_name[:128], "groups": groups, "read_at": now})
        closed = interactions.reconcile(ga, now=now)
        return Response({"ok": True, "groups": len(groups), "closed": closed})
