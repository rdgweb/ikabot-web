"""
Runner: check_status — logs into Ikariam and fetches full account status.

Action code: 100

Complete flow:
1. Resolve credentials from hub config
2. Login via GameClient (lobby auth + server login — unified flow)
3. Fetch game data: cities, global data, military
4. Build and push snapshot to hub

Collects:
- City list with resources, buildings, and population
- Gold, income, research info (base snapshot)
- Free transporters, production rates
- Military units per city
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
import random
import re
import time
from typing import Any

import requests

from core import switches
from core.runner_registry import register_runner
from game_client.exceptions import LoginError
from game_client.parsers.numbers import parse_game_int as _safe_num_like
from services import first_page
from services.short_city import ShortReadComparison
from services.wine_tavern import parse_townhall_state
from runners.base import BaseRunner, RunnerResult

logger = logging.getLogger(__name__)


def _write_wine_debug(city_id: int, city_name: str, html: str) -> None:
    """Persist a small debug artifact with likely wine-related HTML snippets."""
    debug_dir = Path("/tmp/ik-wine-debug")
    debug_dir.mkdir(parents=True, exist_ok=True)

    keywords = [
        "wineConsumptionPerHour",
        "wineSpendings",
        "consumeWine",
        "currentResources",
        "maxResources",
        "producedTradegood",
        "tradegoodProduction",
        "population",
        "citizens",
        "tavern",
        "wine",
    ]

    snippets: list[str] = []
    for keyword in keywords:
        for match in re.finditer(re.escape(keyword), html, re.IGNORECASE):
            start = max(0, match.start() - 220)
            end = min(len(html), match.end() + 320)
            snippet = html[start:end].replace("\n", " ").replace("\r", " ")
            snippets.append(f"=== {keyword} ===\n{snippet}\n")
            if len(snippets) >= 20:
                break
        if len(snippets) >= 20:
            break

    payload = [
        f"city_id={city_id}",
        f"city_name={city_name}",
        "",
        *snippets,
    ]
    (debug_dir / f"city-{city_id}.txt").write_text("\n".join(payload), encoding="utf-8")


_OWN_HIGHSCORE_ROW = re.compile(r'<tr[^>]*class="[^"]*\bown\b[^"]*"[^>]*>(.*?)</tr>', re.S)
_HIGHSCORE_PLACE = re.compile(r'<td[^>]*class="[^"]*\bplace\b[^"]*"[^>]*>\s*([\d.,]+)', re.S)
_HIGHSCORE_SCORE_TD = re.compile(r'<td([^>]*\bclass="[^"]*\bscore\b[^"]*"[^>]*)>([^<]*)', re.S)
_TITLE_ATTR = re.compile(r'\btitle="([^"]*)"')


def keep_unread_cities(cities_data, city_ids, existing_city_map) -> tuple[list, list]:
    """Cities the game lists but whose page could not be read keep their last known data (N-101).

    A city that failed to load used to be left out of the snapshot: the account "lost" the city
    and everything in it (9 cities became 7 on 07/10/2026, for four days). A city that is really
    gone is no longer in the game's own list, so it is not kept.
    Returns (cities in the game's order, ids that were kept from the previous snapshot).
    """
    fresh = {str(city.get("id") or "").strip(): city for city in cities_data if isinstance(city, dict)}
    ordered, kept = [], []
    for info in city_ids or []:
        cid = str((info or {}).get("id") or "").strip()
        if not cid:
            continue
        if cid in fresh:
            ordered.append(fresh.pop(cid))
            continue
        previous = (existing_city_map or {}).get(cid)
        if isinstance(previous, dict):
            ordered.append({**previous, "stale": True})
            kept.append(cid)
    ordered.extend(fresh.values())          # anything read that the list did not name stays
    return ordered, kept


def merge_unread_military(current, previous) -> dict:
    """Fill the cities whose military page could not be read with what the last snapshot had (N-101).

    On 07/10/2026 the military view came back empty for every city of one account and the
    snapshot was saved as "0 troops, 0 ships". It stayed like that for four days and every
    chart and total showed an army that had vanished. Unread is not zero: those cities keep
    their last known numbers, marked ``stale``, until a page is read again.
    """
    current = dict(current) if isinstance(current, dict) else {}
    unread = [cid for cid in (current.get("unread_city_ids") or [])]
    if not unread:
        current.pop("unread_city_ids", None)
        return current
    known = {}
    if isinstance(previous, dict):
        for entry in previous.get("by_city") or []:
            if isinstance(entry, dict) and entry.get("city_id") is not None:
                known[str(entry.get("city_id"))] = entry
    by_city = [entry for entry in (current.get("by_city") or []) if isinstance(entry, dict)]
    for cid in unread:
        entry = known.get(str(cid))
        if entry is not None:
            by_city.append({**entry, "stale": True})
    troops: dict[str, int] = {}
    fleet: dict[str, int] = {}
    for entry in by_city:
        for bucket, key in ((troops, "troops"), (fleet, "fleet")):
            for name, count in (entry.get(key) or {}).items():
                try:
                    bucket[name] = bucket.get(name, 0) + int(count or 0)
                except (TypeError, ValueError):
                    continue
    return {**current, "troops": troops, "fleet": fleet, "by_city": by_city, "unread_city_ids": unread}


def _parse_own_highscore(ajax_text: str) -> dict[str, int] | None:
    """Official total score + rank of the logged-in player.

    Source: GET view=highscore&showMe=1&ajax=1 (default highscoreType=score,
    "Pontuacao total"). The own row is <tr class="... own">. The total is NOT
    building + research + army (the game adds more), so it must come from here.
    """
    try:
        data = json.loads(ajax_text, strict=False)
    except (TypeError, ValueError):
        return None
    html = next(
        (
            entry[1][1]
            for entry in (data if isinstance(data, list) else [])
            if isinstance(entry, list) and len(entry) > 1 and entry[0] == "changeView"
            and isinstance(entry[1], list) and len(entry[1]) > 1 and isinstance(entry[1][1], str)
        ),
        "",
    )
    row = _OWN_HIGHSCORE_ROW.search(html)
    if not row:
        return None
    place = _HIGHSCORE_PLACE.search(row.group(1))
    score_td = _HIGHSCORE_SCORE_TD.search(row.group(1))
    if not score_td:
        return None
    # Large scores are abbreviated in the cell text (e.g. "3,43 Mi"); the exact
    # value is in the title attribute. Never store an abbreviated number.
    title = _TITLE_ATTR.search(score_td.group(1))
    raw = title.group(1).strip() if title and re.search(r"\d", title.group(1)) else score_td.group(2).strip()
    if not re.fullmatch(r"[\d.,\s  ]+", raw):
        return None
    total = _safe_num_like(raw)
    if total <= 0:
        return None
    return {
        "total": total,
        "place": _safe_num_like(place.group(1)) if place else 0,
    }


def _own_alliance(island: dict[str, Any], own_city_id: int | str) -> dict[str, str] | None:
    """N-326: {tag, id} of the player's alliance from an island view; tag "" = no alliance; None = city not found."""
    for city in (island or {}).get("cities") or []:
        if isinstance(city, dict) and str(city.get("id") or "") == str(own_city_id):
            return {"tag": str(city.get("ally_tag") or "").strip(), "id": str(city.get("ally_id") or "").strip()}
    return None


def _own_score_breakdown(island: dict[str, Any], own_city_id: int | str) -> dict[str, int] | None:
    """Building/research/army scores of the account, from an island view (avatarScores)."""
    owner_id = next(
        (
            str(city.get("owner_id") or "")
            for city in (island.get("cities") or [])
            if isinstance(city, dict) and str(city.get("id") or "") == str(own_city_id)
        ),
        "",
    )
    score = (island.get("avatar_scores") or {}).get(owner_id) if owner_id else None
    if not isinstance(score, dict):
        return None
    return {
        "building": int(score.get("building_score") or 0),
        "research": int(score.get("research_score") or 0),
        "army": int(score.get("army_score") or 0),
    }


def _merge_existing_building_progress(city_data: dict[str, Any], existing_city: dict[str, Any] | None) -> dict[str, Any]:
    """Preserve useful construction metadata from the previous snapshot.

    The city page occasionally keeps `constructionSite` without re-sending a
    reliable end timestamp. When the previous snapshot had a still-future
    `construction_end_at` for the same building/position/level, keep it.
    """
    if not isinstance(city_data, dict) or not isinstance(existing_city, dict):
        return city_data

    now_ts = int(time.time())
    existing_by_position = {
        int(item.get("position")): item
        for item in (existing_city.get("buildings") or [])
        if isinstance(item, dict) and str(item.get("position", "")).strip() != ""
    }

    merged_buildings: list[dict[str, Any]] = []
    for item in city_data.get("buildings") or []:
        if not isinstance(item, dict):
            merged_buildings.append(item)
            continue
        current = dict(item)
        previous = existing_by_position.get(int(current.get("position", -1)))
        if not isinstance(previous, dict):
            merged_buildings.append(current)
            continue

        prev_end_at = _safe_num_like(previous.get("construction_end_at"), 0)
        same_building = str(previous.get("building") or "") == str(current.get("building") or "")
        same_level = _safe_num_like(previous.get("level"), 0) == _safe_num_like(current.get("level"), 0)
        if current.get("is_upgrading") and prev_end_at > now_ts and same_building and same_level:
            current.setdefault("construction_end_at", prev_end_at)
        merged_buildings.append(current)

    city_data["buildings"] = merged_buildings
    return city_data


@register_runner(100)
class CheckStatusRunner(BaseRunner):
    """Full account status check — login + collect all game data.

    Inputs (from job):
        (none required — credentials fetched from hub config)

    Result data:
        snapshot pushed to hub via update_snapshot API
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}
        if not isinstance(inputs, dict):
            inputs = {}

        self.log(jid, "info", "Iniciando verificação de status da conta")

        try:
            # ── 1. Resolve credentials ──
            creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
            if not creds:
                self.log(jid, "error", "Credenciais não encontradas para a conta")
                return RunnerResult(success=False, data={"error": "missing_credentials"})

            email = creds["email"]
            server = creds["server"]

            self.log(jid, "info", f"Servidor: {server} | Email: {email[:3]}***")

            # ── 2. Login via GameClient (unified auth flow) ──
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)

            # Extract account metadata from login result
            info = client.account_info
            player_name = info.get("player_name", "?")
            server_lang = info.get("server_lang", "")
            server_number = info.get("server_number", "")
            self.log(jid, "info", f"Conta: {player_name} | s{server_number}-{server_lang}")

            # Persist lobby token + game session
            new_lobby_token = client.lobby_token
            if ga_id:
                self.save_game_client(ga_id, client)
                self.hub.report_session(
                    ga_id, client.export_cookies(), new_lobby_token, user_agent=client.user_agent,
                )

            # ── 3. Fetch game data (uses client.session for raw GETs) ──
            session = client.session  # StrictProxySession with game headers set
            url_base = client._server_url + "?"

            # 3a. Fetch city list from homepage
            self.log(jid, "info", "Buscando lista de cidades...")
            html = first_page.take(client) or session.get(url_base, timeout=30).text

            if "index.php?logout" in html or '<a class="logout"' in html:
                self.log(jid, "error", "Sessão expirada imediatamente após login")
                return RunnerResult(success=False, data={"error": "session_expired"})

            city_ids = self._extract_city_ids(html)
            self.log(jid, "info", f"Encontradas {len(city_ids)} cidades")

            # 3b. Fetch global data
            self.log(jid, "info", "Buscando dados globais...")
            global_data = self._fetch_global_data(session, url_base)

            # 3c. Fetch each city's details
            cities_data = []
            comparison = ShortReadComparison(client) if ga_id and switches.text(switches.SHORT_READ_ACCOUNT) == str(ga_id) else None
            for i, cid in enumerate(city_ids):
                self.log(jid, "info", f"Buscando cidade {i + 1}/{len(city_ids)} (id={cid['id']})...")
                time.sleep(random.uniform(0.8, 2.0))  # Human-like delay
                city_data = self._fetch_city_data(session, url_base, cid["id"], comparison)
                if city_data:
                    if not city_data.get("tradegood") and cid.get("tradegood"):
                        city_data["tradegood"] = cid["tradegood"]
                    cities_data.append(city_data)
                    self.log(
                        jid, "info",
                        f"  {city_data.get('name', '?')} — "
                        f"Madeira: {city_data.get('wood', 0):,} | "
                        f"Vinho: {city_data.get('wine', 0):,} | "
                        f"Mármore: {city_data.get('marble', 0):,} | "
                        f"Cristal: {city_data.get('crystal', 0):,} | "
                        f"Enxofre: {city_data.get('sulfur', 0):,}",
                    )

            # 3d. Fetch military data
            self.log(jid, "info", "Buscando dados militares...")
            military_data = self._fetch_military_data(session, url_base, html, city_ids, cities_data)

            # ── 4. Build and push snapshot ──
            self.log(jid, "info", "Enviando snapshot ao hub...")
            total_city_wine_consumption = sum(
                int(city.get("wine_consumption") or 0)
                for city in cities_data
                if isinstance(city, dict)
            )
            total_city_wine_consumption_gross = sum(
                int(city.get("wine_consumption_gross") or 0)
                for city in cities_data
                if isinstance(city, dict)
            )
            total_city_wine_savings = sum(
                int(city.get("wine_savings") or 0)
                for city in cities_data
                if isinstance(city, dict)
            )
            existing_snapshot = None
            try:
                existing_snapshot = self.hub.get_snapshot(game_account_id=ga_id)
            except Exception:
                existing_snapshot = None
            existing_base = existing_snapshot.get("base_snapshot") if isinstance(existing_snapshot, dict) else {}
            # N-101: cities whose military page could not be read keep what the last snapshot had
            military_data = merge_unread_military(
                military_data, existing_snapshot.get("military") if isinstance(existing_snapshot, dict) else None,
            )
            if military_data.get("unread_city_ids"):
                self.log(jid, "warn", "Militar: pagina de {} cidade(s) nao pode ser lida; mantidos os numeros do snapshot anterior.".format(
                    len(military_data["unread_city_ids"])))
            existing_cities = existing_snapshot.get("cities") if isinstance(existing_snapshot, dict) else []
            existing_city_map = {
                str(city.get("id") or "").strip(): city
                for city in (existing_cities if isinstance(existing_cities, list) else [])
                if isinstance(city, dict) and str(city.get("id") or "").strip()
            }
            cities_data = [
                _merge_existing_building_progress(
                    city,
                    existing_city_map.get(str(city.get("id") or "").strip()),
                )
                for city in cities_data
                if isinstance(city, dict)
            ]
            cities_data = self._merge_city_building_sync_data(cities_data, existing_cities)
            # N-101: a city whose page could not be read keeps what the last snapshot had
            cities_data, unread_cities = keep_unread_cities(cities_data, city_ids, existing_city_map)
            if unread_cities:
                self.log(jid, "warn", "Cidades: {} cidade(s) nao puderam ser lidas; mantidos os dados do snapshot anterior.".format(len(unread_cities)))

            # ── Recursos premium: le inventario + negociante e guarda no snapshot ──
            # Leitura barata (2 requests); nao ativa nem troca nada.
            premium_state = existing_base.get("premium_state") or {}
            try:
                ref_city_id = None
                for _c in cities_data:
                    if isinstance(_c, dict) and str(_c.get("id") or "").strip():
                        ref_city_id = int(str(_c.get("id")).strip())
                        break
                if ref_city_id is not None:
                    inv = client.get_premium_inventory(ref_city_id)
                    inv_items = inv.get("items") or []
                    trader = {}
                    try:
                        trader = client.get_premium_trader_state(ref_city_id)
                    except Exception as _te:
                        self.log(jid, "info", f"Negociante premium indisponivel: {_te}")
                    premium_state = {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "city_id": ref_city_id,
                        "items": inv_items,
                        "usable_direct_count": sum(1 for it in inv_items if it.get("usable_direct")),
                        "trader": trader,
                    }
                    self.log(jid, "info", f"Premium: {len(inv_items)} itens ({premium_state['usable_direct_count']} usaveis direto)")
            except Exception as _pe:
                self.log(jid, "info", f"Leitura premium ignorada: {_pe}")

            # ── Porto: barcos comprados/bonus/custo (frota e' global da conta) ──
            port_state = existing_base.get("port_state") or {}
            try:
                ref_city_id2 = None
                for _c in cities_data:
                    if isinstance(_c, dict) and str(_c.get("id") or "").strip():
                        ref_city_id2 = int(str(_c.get("id")).strip())
                        break
                if ref_city_id2 is not None:
                    ps = client.get_port_state(ref_city_id2)
                    port_state = {
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "transporter_count": ps.get("transporter_count", 0),
                        "transporter_max": ps.get("transporter_max", 0),
                        "transporter_bonus": ps.get("transporter_bonus", 0),
                        "transporter_next_cost": ps.get("transporter_next_cost", 0),
                        "transporter_buyable": ps.get("transporter_buyable", False),
                        "freighter_count": ps.get("freighter_count", 0),
                        "freighter_max": ps.get("freighter_max", 0),
                        "freighter_bonus": ps.get("freighter_bonus", 0),
                        "freighter_next_cost": ps.get("freighter_next_cost", 0),
                        "freighter_buyable": ps.get("freighter_buyable", False),
                    }
                    self.log(jid, "info", f"Porto: {port_state['transporter_count']} mercantes comprados + {port_state['transporter_bonus']} bonus")
            except Exception as _poe:
                self.log(jid, "info", f"Leitura do porto ignorada: {_poe}")

            # ── Pontuacao do jogador: total oficial + posicao (tela de Pontuacao)
            #    e detalhamento construcao/pesquisa/exercito (visao da ilha) ──
            player_score = existing_base.get("player_score") or {}
            own_island = None
            try:
                own = _parse_own_highscore(
                    session.get(f"{url_base}view=highscore&showMe=1&ajax=1", timeout=30).text
                )
                if own:
                    breakdown = {}
                    ref_city_id3 = next(
                        (str(_c.get("id")).strip() for _c in cities_data
                         if isinstance(_c, dict) and str(_c.get("id") or "").strip()),
                        None,
                    )
                    if ref_city_id3:
                        try:
                            own_island = client.fetch_island_by_city_id(ref_city_id3)
                            breakdown = _own_score_breakdown(own_island, ref_city_id3) or {}
                        except Exception as _be:
                            self.log(jid, "info", f"Detalhamento da pontuacao ignorado: {_be}")
                    player_score = {**breakdown, **own, "updated_at": datetime.now(timezone.utc).isoformat()}
                    self.log(jid, "info", f"Pontuacao total: {own['total']:,} (ranking #{own['place']:,})")
            except Exception as _se:
                self.log(jid, "info", f"Leitura da pontuacao ignorada: {_se}")

            # ── N-326: alliance tag of the player (the own city on the island view) ──
            alliance = existing_base.get("alliance") or {}
            try:
                ref_city_id4 = next(
                    (str(_c.get("id")).strip() for _c in cities_data
                     if isinstance(_c, dict) and str(_c.get("id") or "").strip()),
                    None,
                )
                if ref_city_id4:
                    if own_island is None:
                        own_island = client.fetch_island_by_city_id(ref_city_id4)
                    found = _own_alliance(own_island, ref_city_id4)
                    if found is not None:
                        alliance = {**found, "updated_at": datetime.now(timezone.utc).isoformat()}
                        self.log(jid, "info", f"Aliança: {found['tag'] or 'nenhuma'}")
            except Exception as _ae:
                self.log(jid, "info", f"Leitura da aliança ignorada: {_ae}")

            snapshot = {
                "base_snapshot": {
                    "player_name": player_name,
                    "server_id": f"s{server_number}-{server_lang}",
                    "gold": global_data.get("gold", 0),
                    "income": global_data.get("income", 0),
                    "upkeep": global_data.get("upkeep", 0),
                    "scientists_upkeep": global_data.get("scientistsUpkeep", 0),
                    "god_gold_result": global_data.get("godGoldResult", 0),
                    "ambrosia": (global_data.get("ambrosia") if global_data.get("ambrosia") is not None
                                 else existing_base.get("ambrosia")),
                    "alliance": alliance,
                    "bad_tax_accountant": global_data.get("badTaxAccountant", 0),
                    "free_transporters": global_data.get("freeTransporters", 0),
                    "max_transporters": global_data.get("maxTransporters", 0),
                    "free_freighters": global_data.get("freeFreighters", 0),
                    "max_freighters": global_data.get("maxFreighters", 0),
                    "resource_production": global_data.get("resourceProduction", 0),
                    "tradegood_production": global_data.get("tradegoodProduction", 0),
                    "wine_spendings": total_city_wine_consumption,
                    "wine_spendings_gross": total_city_wine_consumption_gross,
                    "wine_savings": total_city_wine_savings,
                    "wine_spendings_header": global_data.get("wineSpendings", 0),
                    "city_count": len(cities_data),
                    "current_favor": existing_base.get("current_favor", 0),
                    "daily_login_state": existing_base.get("daily_login_state") or {},
                    "favor_rewards": existing_base.get("favor_rewards") or {},   # N-457: read by Trocar Favor
                    "research_state": existing_base.get("research_state") or {},
                    "academy_cities": existing_base.get("academy_cities") or {},
                    "academy_updated_at": existing_base.get("academy_updated_at", ""),
                    # N-141: read by Ajustar Sacerdotes (ac=35); the status keeps them
                    "island_wonders": existing_base.get("island_wonders") or {},
                    "temples_updated_at": existing_base.get("temples_updated_at", ""),
                    "attack_alert_state": existing_base.get("attack_alert_state") or {},
                    "vacation_state": existing_base.get("vacation_state") or {},
                    "research_city_id": existing_base.get("research_city_id"),
                    "research_city_name": existing_base.get("research_city_name", ""),
                    "research_current_type": existing_base.get("research_current_type", ""),
                    "research_updated_at": existing_base.get("research_updated_at", ""),
                    "shrine_city_id": existing_base.get("shrine_city_id"),
                    "shrine_city_name": existing_base.get("shrine_city_name", ""),
                    "shrine_level": existing_base.get("shrine_level", 0),
                    "shrine_researched_gods": existing_base.get("shrine_researched_gods") or [],
                    "shrine_gods": existing_base.get("shrine_gods") or {},
                    "shrine_updated_at": existing_base.get("shrine_updated_at", ""),
                    "premium_state": premium_state,
                    "port_state": port_state,
                    "player_score": player_score,
                    **({"short_read": comparison.summary()} if comparison else {}),
                },
                "cities": cities_data,
                "military": military_data,
                "source_job_id": jid,
            }

            try:
                self.hub.update_snapshot(aid, snapshot, game_account_id=ga_id)
                self.log(jid, "info", "Snapshot enviado com sucesso")
            except Exception as e:
                self.log(jid, "warning", f"Falha ao enviar snapshot: {e}")
            else:
                try:
                    from runners.alliance import bootstrap
                    bootstrap(self, client, aid, ga_id, alliance, existing_base, snapshot)
                except Exception:
                    self.log(jid, "warn", "Permissões da Embaixada ainda não verificadas.")

            if self.temples_refresh_needed(cities_data, existing_base):
                try:
                    self.hub.spawn_job(jid, action_code=35, inputs={"target_mode": "keep"}, delay_seconds=2 * 60)
                    self.log(jid, "info", "Leitura de templos e milagres agendada (mais de 6 h sem atualizar)")
                except Exception as exc:
                    self.log(jid, "warning", f"Nao foi possivel agendar a leitura dos templos: {exc}")

            if self.workshop_refresh_needed(cities_data, existing_base):
                try:
                    self.hub.spawn_job(jid, action_code=1205, inputs={}, delay_seconds=3 * 60)
                    self.log(jid, "info", "Leitura da Oficina agendada (mais de 7 dias sem atualizar)")
                except Exception as exc:
                    self.log(jid, "warning", f"Nao foi possivel agendar a leitura da Oficina: {exc}")

            if self._building_options_refresh_needed(cities_data):
                try:
                    self.hub.spawn_job(jid, action_code=1001, inputs={}, delay_seconds=5 * 60)
                    self.log(jid, "info", "Sync de edificios agendado para complementar build options")
                except Exception as exc:
                    self.log(jid, "warning", f"Nao foi possivel agendar sync de edificios: {exc}")

            self.log(
                jid, "info",
                f"Status concluído: {len(cities_data)} cidades, "
                f"ouro={global_data.get('gold', 0):,}",
            )
            return RunnerResult(success=True, data=snapshot)

        except LoginError as e:
            self.log(jid, "error", f"Falha no login: {e}")
            return RunnerResult(success=False, data={"error": "login_failed", "detail": str(e)})
        except Exception as exc:
            # Erros de rede transitorios (timeout, conexao) nao sao "inesperados":
            # reagenda em vez de falhar o job.
            if self.is_network_error(exc):
                return self.network_error_result(jid, exc)
            logger.exception("CheckStatusRunner failed for account %s", aid)
            self.log(jid, "error", f"Erro inesperado: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

    def _merge_city_building_sync_data(self, fresh_cities: list[dict], existing_cities_raw: Any) -> list[dict]:
        existing_cities = existing_cities_raw if isinstance(existing_cities_raw, list) else []
        existing_map = {
            str(city.get("id")): city
            for city in existing_cities
            if isinstance(city, dict) and str(city.get("id") or "").strip()
        }
        merged: list[dict] = []
        for city in fresh_cities:
            city_id = str(city.get("id") or "").strip()
            existing = existing_map.get(city_id) or {}
            if existing.get("available_build_options"):
                city["available_build_options"] = existing.get("available_build_options") or []
            if existing.get("build_options_synced_at"):
                city["build_options_synced_at"] = existing.get("build_options_synced_at")
            if existing.get("locked_positions"):                         # N-339
                city["locked_positions"] = existing.get("locked_positions") or []
            if existing.get("bureaucracy_researched") is not None:
                city["bureaucracy_researched"] = existing.get("bureaucracy_researched")
            if existing.get("shrine_state"):
                city["shrine_state"] = existing.get("shrine_state") or {}
            if existing.get("miracle_state"):
                city["miracle_state"] = existing.get("miracle_state") or {}
            if existing.get("academy_state"):
                city["academy_state"] = existing.get("academy_state") or {}
            if "current_favor" in existing:
                city["current_favor"] = existing.get("current_favor")
            if existing.get("daily_login_bonus_city"):
                city["daily_login_bonus_city"] = True
            merged.append(city)
        return merged

    TEMPLES_STALE_SECONDS = 6 * 3600

    @classmethod
    def temples_refresh_needed(cls, cities: list[dict], base: dict) -> bool:
        """N-141: the account has a temple and its temples/miracles were not read in the last 6 hours."""
        has_temple = any(
            str(b.get("building") or "") == "temple"
            for city in cities if isinstance(city, dict)
            for b in (city.get("buildings") or []) if isinstance(b, dict)
        )
        if not has_temple:
            return False
        raw = str((base or {}).get("temples_updated_at") or "").strip()
        if not raw:
            return True
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - when).total_seconds() > cls.TEMPLES_STALE_SECONDS

    WORKSHOP_STALE_SECONDS = 7 * 24 * 3600

    @classmethod
    def workshop_refresh_needed(cls, cities: list[dict], base: dict) -> bool:
        """N-347: the account has a Workshop and it was not read in the last 7 days (1203 also reads it each cycle)."""
        has_workshop = any(
            str(b.get("building") or "") == "workshop"
            for city in cities if isinstance(city, dict)
            for b in (city.get("buildings") or []) if isinstance(b, dict)
        )
        if not has_workshop:
            return False
        raw = str(((base or {}).get("workshop") or {}).get("read_at") or "").strip()
        if not raw:
            return True
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return True
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - when).total_seconds() > cls.WORKSHOP_STALE_SECONDS

    def _building_options_refresh_needed(self, cities: list[dict]) -> bool:
        stale_seconds = self.get_building_options_stale_seconds()
        now = datetime.now(timezone.utc)
        for city in cities:
            options = city.get("available_build_options") or []
            synced_at_raw = city.get("build_options_synced_at")
            buildings = city.get("buildings") or []
            has_empty_slot = any(
                str(item.get("building") or "").strip() == "empty"
                for item in buildings
                if isinstance(item, dict)
            )
            if not has_empty_slot:
                continue
            if not synced_at_raw:
                return True
            try:
                synced_at = datetime.fromisoformat(str(synced_at_raw).replace("Z", "+00:00"))
                if synced_at.tzinfo is None:
                    synced_at = synced_at.replace(tzinfo=timezone.utc)
                if (now - synced_at.astimezone(timezone.utc)).total_seconds() > stale_seconds:
                    return True
            except Exception:
                return True
            if not options:
                return True
        return False

    # ══════════════════════════════════════════════════════════════════
    # GAME DATA EXTRACTION (matching ikabot parsing)
    # ══════════════════════════════════════════════════════════════════

    def _extract_city_ids(self, html: str) -> list[dict]:
        """Extract city list from homepage HTML.

        ikabot extracts from: relatedCityData: JSON.parse('...')
        """
        cities = []

        # Method 1: relatedCityData JSON (primary — what ikabot uses)
        # The JSON is escaped with \" inside a JS string literal
        match = re.search(r"relatedCityData:\s*JSON\.parse\('(.*?)'\)", html)
        if match:
            try:
                raw = match.group(1)
                # Unescape: \" → " and \\\\ → \\ then \' → '
                clean = raw.replace('\\"', '"').replace("\\\\'", "'").replace("\\\\", "\\")
                data = json.loads(clean)
                for key, city_info in data.items():
                    if not isinstance(city_info, dict):
                        continue
                    if city_info.get("relationship") == "ownCity":
                        # key is like "city_27010"
                        cid = city_info.get("id", 0)
                        if not cid and "_" in key:
                            try:
                                cid = int(key.split("_")[1])
                            except (ValueError, IndexError):
                                pass
                        cities.append({
                            "id": int(cid),
                            "name": city_info.get("name", ""),
                            "coords": city_info.get("coords", ""),
                            "tradegood": int(city_info.get("tradegood", 0)),
                        })
                if cities:
                    logger.info("Extracted %d cities from relatedCityData", len(cities))
                    return cities
            except Exception as e:
                logger.warning("Failed to parse relatedCityData: %s", e)

        # Method 2: dropdown/citySelect options
        pattern = re.compile(
            r'cityId[=:](\d+).*?(?:cityName|name)[=:]["\'](.*?)["\']',
            re.DOTALL,
        )
        for m in pattern.finditer(html):
            cities.append({"id": int(m.group(1)), "name": m.group(2), "coords": "", "tradegood": 0})

        # Method 3: at minimum, get current city
        if not cities:
            m = re.search(r'currentCityId["\s:=]+(\d+)', html)
            if m:
                cities.append({"id": int(m.group(1)), "name": "", "coords": "", "tradegood": 0})

        return cities

    def _fetch_global_data(self, session: requests.Session, url_base: str) -> dict:
        """Fetch global account data (gold, income, transporters, production).

        ikabot: GET view=updateGlobalData&ajax=1
        Response: JSON array, data at [0][1]["headerData"]
        """
        try:
            resp = session.get(
                f"{url_base}view=updateGlobalData&ajax=1",
                timeout=30,
            )
            data = json.loads(resp.text, strict=False)
            # ikabot: json_data = data[0][1]["headerData"]
            header_data = data[0][1]["headerData"]

            return {
                "gold": _safe_num_like(header_data.get("gold")),
                "income": _safe_num_like(header_data.get("income")),
                "upkeep": _safe_num_like(header_data.get("upkeep")),
                "scientistsUpkeep": _safe_num_like(header_data.get("scientistsUpkeep")),
                # N-76: the two bonuses the game adds to the income in its own gold tooltip
                # ("Deuses (Pluto)" and "Recibos de Ouro Aumentados"); zero when not active
                "godGoldResult": _safe_num_like(header_data.get("godGoldResult")),
                # N-326: the player's Ambrosia, from the same header (None when the game does not send it)
                "ambrosia": None if header_data.get("ambrosia") is None else _safe_num_like(header_data.get("ambrosia")),
                "badTaxAccountant": _safe_num_like(header_data.get("badTaxAccountant")),
                "freeTransporters": _safe_num_like(header_data.get("freeTransporters")),
                "maxTransporters": _safe_num_like(header_data.get("maxTransporters")),
                "freeFreighters": _safe_num_like(header_data.get("freeFreighters")),
                "maxFreighters": _safe_num_like(header_data.get("maxFreighters")),
                # NOTE: production rates from the Ikariam API are per-SECOND, not per-hour
                # Dashboard must convert: rate_per_hour = rate * 3600
                "resourceProduction": float(header_data.get("resourceProduction", 0) or 0),
                "tradegoodProduction": float(header_data.get("tradegoodProduction", 0) or 0),
                "wineSpendings": _safe_num_like(header_data.get("wineSpendings")),
                "currentResources": header_data.get("currentResources", {}),
            }
        except Exception as e:
            logger.warning("Failed to fetch global data: %s", e)
            return {}

    def _fetch_city_data(self, session: requests.Session, url_base: str, city_id: int, comparison=None) -> dict | None:
        """Fetch detailed city data.

        ikabot: GET view=city&cityId={city_id}
        JSON is between "updateBackgroundData" and "updateTemplateData" in HTML.
        """
        if comparison:
            comparison.read(city_id)           # N-461: before the page opens the city, to see if it also works from another
        try:
            resp = session.get(f"{url_base}view=city&cityId={city_id}", timeout=30)
            html = resp.text

            # Extract JSON between updateBackgroundData and updateTemplateData
            # ikabot: re.search(r'"updateBackgroundData",\s?([\s\S]*?)\],\["updateTemplateData"', html)
            match = re.search(
                r'"updateBackgroundData",\s?([\s\S]*?)\],\s*\["updateTemplateData"',
                html,
            )
            if not match:
                logger.warning("Could not extract city JSON for city %d", city_id)
                return None

            city_json_str = match.group(1)
            city = json.loads(city_json_str, strict=False)

            def parse_js_json(var_name: str) -> dict[str, Any]:
                match = re.search(rf'{var_name}:\s*JSON\.parse\(\'(.*?)\'\)', html)
                if not match:
                    return {}
                raw = match.group(1)
                try:
                    clean = raw.replace('\\"', '"').replace("\\\\'", "'").replace("\\\\", "\\")
                    return json.loads(clean)
                except Exception:
                    return {}

            current_resources = parse_js_json("currentResources")
            max_resources = parse_js_json("maxResources")
            branch_office_resources = parse_js_json("branchOfficeResources")

            action_request_match = re.search(r'"actionRequest"\s*:\s*"([a-f0-9]+)"', html)
            action_request = action_request_match.group(1) if action_request_match else ""

            # Extract population data from currentResources JSON
            population = int(float(current_resources.get("population", 0) or 0)) if current_resources else 0
            citizens = int(float(current_resources.get("citizens", 0) or 0)) if current_resources else 0

            # Fallback to the legacy regex if the JS payload is missing.
            if current_resources:
                wood = int(float(current_resources.get("resource", 0) or 0))
                marble = int(float(current_resources.get("2", 0) or 0))
                wine = int(float(current_resources.get("1", 0) or 0))
                crystal = int(float(current_resources.get("3", 0) or 0))
                sulfur = int(float(current_resources.get("4", 0) or 0))
            else:
                # "resource":wood,"1":wine,"2":marble,"3":crystal,"4":sulfur
                res_match = re.search(
                    r'"resource":(\d+),"2":(\d+),"1":(\d+),"4":(\d+),"3":(\d+)',
                    html,
                )
                wood = wine = marble = crystal = sulfur = 0
                if res_match:
                    wood = int(res_match.group(1))
                    marble = int(res_match.group(2))
                    wine = int(res_match.group(3))
                    sulfur = int(res_match.group(4))    # key "4" = sulfur
                    crystal = int(res_match.group(5))   # key "3" = crystal

            # Extract warehouse capacity (ikabot pattern: maxResources: JSON.parse('{"resource":NNN,...)
            warehouse_capacity = int(float(max_resources.get("resource", 0) or 0)) if max_resources else 0
            if not warehouse_capacity:
                wh_match = re.search(r'maxResources:\s*JSON\.parse\(\'\{\\"resource\\":(\d+),', html)
                if not wh_match:
                    # Fallback: try inline JSON format
                    wh_match = re.search(r'"maxResources":(\d+)', html)
                warehouse_capacity = int(wh_match.group(1)) if wh_match else 0

            # Extract per-city wine consumption.
            # The city HTML exposes multiple wine values. The one that matches
            # the in-game city/resource panel is the JSON-ish block that comes
            # with producedTradegood/currentResources.
            wine_patterns = [
                r'"producedTradegood":\d+,"wineSpendings":([-\d.,]+)',
                r'"producedTradegood":"\d+".*?"wineSpendings":([-\d.,]+)',
                r'\\?"wineConsumptionPerHour\\?"\s*:\s*\\?"?([-\d.,]+)',
                r'wineConsumptionPerHour\s*:\s*"?(?:\\?")?([-\d.,]+)',
                r'consumeWine\s*:\s*"?(?:\\?")?([-\d.,]+)',
                r'/\*\s*wine spendings in city per hour\s*\*/\s*wineSpendings:\s*([-\d.,]+)',
            ]
            wine_consumption = 0
            for pattern in wine_patterns:
                wine_match = re.search(pattern, html)
                if wine_match:
                    wine_consumption = abs(_safe_num_like(wine_match.group(1), default=0))
                    if wine_consumption:
                        break
            wine_gross_match = re.search(
                r'/\*\s*wine spendings in city per hour\s*\*/\s*wineSpendings:\s*([-\d.,]+)',
                html,
            )
            wine_consumption_gross = (
                abs(_safe_num_like(wine_gross_match.group(1), default=0))
                if wine_gross_match else 0
            )
            if wine_consumption_gross == 0 and wine_consumption > 0:
                wine_consumption_gross = wine_consumption
            wine_savings = max(wine_consumption_gross - wine_consumption, 0)
            if wine_consumption == 0:
                _write_wine_debug(city_id, str(city.get("name") or ""), html)

            # Extract free citizens from HTML as fallback
            free_citizens_match = re.search(r'js_GlobalMenu_citizens">(.*?)</span>', html)
            free_citizens = 0
            if free_citizens_match:
                free_citizens_str = re.sub(r'\D', '', free_citizens_match.group(1))
                free_citizens = int(free_citizens_str) if free_citizens_str else 0

            action_points_current = 0
            action_points_match = re.search(
                r'id="js_GlobalMenu_maxActionPoints"[^>]*>\s*([+\-\d.,]+)\s*<',
                html,
                re.I,
            )
            if action_points_match:
                action_points_current = _safe_num_like(action_points_match.group(1), default=0)

            produced_tradegood_match = re.search(r'producedTradegood:\s*"?(\d+)"?', html)
            produced_tradegood = int(produced_tradegood_match.group(1)) if produced_tradegood_match else 0

            resource_prod_match = re.search(r'resourceProduction:\s*([0-9.]+)', html)
            resource_production_per_hour = (
                round(float(resource_prod_match.group(1)) * 3600, 1)
                if resource_prod_match else 0.0
            )
            tradegood_prod_match = re.search(r'tradegoodProduction:\s*([0-9.]+)', html)
            tradegood_production_per_hour = (
                round(float(tradegood_prod_match.group(1)) * 3600, 1)
                if tradegood_prod_match else 0.0
            )

            page_points = action_points_current

            # Parse buildings from position array
            slot_types_by_position: dict[int, str] = {}
            for pos_match in re.finditer(
                r'id=["\']position(\d+)["\'][^>]*class=["\'][^"\']*building\s+([^"\']+)["\']',
                html,
                re.IGNORECASE,
            ):
                raw_classes = pos_match.group(2)
                classes = [part.strip() for part in raw_classes.split() if part.strip()]
                slot_type = ""
                if "buildingGround" in classes:
                    idx = classes.index("buildingGround")
                    if idx + 1 < len(classes):
                        slot_type = classes[idx + 1]
                elif "constructionSite" in classes:
                    idx = classes.index("constructionSite")
                    if idx + 1 < len(classes):
                        slot_type = classes[idx + 1]
                if slot_type:
                    slot_types_by_position[int(pos_match.group(1))] = slot_type

            dom_state_by_position: dict[int, dict[str, Any]] = {}
            for pos_match in re.finditer(
                r'id=["\']position(\d+)["\'][^>]*class=["\']([^"\']+)["\']',
                html,
                re.IGNORECASE,
            ):
                classes = [part.strip() for part in pos_match.group(2).split() if part.strip()]
                dom_state_by_position[int(pos_match.group(1))] = {
                    "classes": classes,
                    "is_busy": "constructionSite" in classes,
                    "is_empty": "buildingGround" in classes,
                }

            if comparison:
                comparison.check(city_id, {
                    "city": city, "stock": current_resources, "capacity": max_resources, "market": branch_office_resources,
                    "tradegood": produced_tradegood, "resourceProduction": resource_production_per_hour,
                    "tradegoodProduction": tradegood_production_per_hour, "wine": wine_consumption,
                    "points": page_points, "drawn": dom_state_by_position,
                })

            buildings = []
            positions = city.get("position", [])
            for i, pos in enumerate(positions):
                if not isinstance(pos, dict):
                    continue
                building_name = pos.get("building", "")
                slot_type = str(pos.get("type") or slot_types_by_position.get(i) or "").strip()
                level = int(pos.get("level", 0)) if "level" in pos else 0
                json_is_busy = "constructionSite" in building_name
                dom_state = dom_state_by_position.get(i) or {}
                is_busy = bool(dom_state.get("is_busy")) if dom_state else json_is_busy
                if json_is_busy:
                    building_name = building_name.replace("constructionSite", "")
                if "buildingGround" in building_name or bool(dom_state.get("is_empty")):
                    building_name = "empty"

                # Extract construction end time when building is upgrading.
                # The game's position JSON may provide constructionEnd or enddate
                # as a Unix timestamp. Store it so runners can calculate accurate
                # wait times instead of relying solely on ika-tools estimates.
                construction_end_at = 0
                if is_busy:
                    raw_end = (
                        pos.get("constructionEnd")
                        or pos.get("enddate")
                        or pos.get("construction_end")
                        or 0
                    )
                    try:
                        construction_end_at = int(float(raw_end or 0))
                    except Exception:
                        construction_end_at = 0
                    # Ikariam puts the construction end time at city level (endUpgradeTime)
                    # for new builds; the per-position fields may be absent.
                    if not construction_end_at:
                        under = city.get("underConstruction")
                        if under is not None and int(float(under or -1)) == i:
                            try:
                                construction_end_at = int(float(city.get("endUpgradeTime") or 0))
                            except Exception:
                                construction_end_at = 0

                entry: dict = {
                    "position": i,
                    "building": building_name.strip(),
                    "type": slot_type,
                    "level": level,
                    "is_upgrading": is_busy,
                    # N-50: what the game lets each slot hold (reorder buildings)
                    "building_id": pos.get("buildingId"),
                    "ground_id": pos.get("groundId"),
                    "allowed": [int(b) for b in (pos.get("allowedBuildings") or []) if str(b).lstrip("-").isdigit()],
                }
                if construction_end_at:
                    entry["construction_end_at"] = construction_end_at
                buildings.append(entry)

            townhall_position = next(
                (
                    int(entry.get("position", 0))
                    for entry in buildings
                    if str(entry.get("building") or "").strip().lower() == "townhall"
                ),
                0,
            )
            townhall_metrics = self._fetch_townhall_metrics(
                session=session,
                url_base=url_base,
                city_id=city_id,
                position=townhall_position,
                action_request=action_request,
            )
            occupied_space = int(townhall_metrics.get("occupied_space") or population or 0)
            max_pop = int(townhall_metrics.get("max_inhabitants") or population or 0)
            action_points_max = int(townhall_metrics.get("action_points_max") or action_points_current or 0)
            if townhall_metrics.get("action_points_available") is not None:
                action_points_current = int(townhall_metrics.get("action_points_available") or 0)

            def safe_int(val, default=0):
                if val is None:
                    return default
                try:
                    return int(float(str(val)))
                except (ValueError, TypeError):
                    return default

            return {
                "id": city.get("id", city_id),
                "name": city.get("name", ""),
                "island_id": safe_int(city.get("islandId")),
                "x": safe_int(city.get("islandXCoord")),
                "y": safe_int(city.get("islandYCoord")),
                "tradegood": produced_tradegood or safe_int(city.get("tradegood")),
                "produced_tradegood": produced_tradegood,
                "wood": wood,
                "wine": wine,
                "marble": marble,
                "crystal": crystal,
                "sulfur": sulfur,
                "warehouse_capacity": warehouse_capacity,
                "current_resources": current_resources,
                "market_resources": branch_office_resources,
                "max_resources": max_resources,
                "resource_production_per_hour": resource_production_per_hour,
                "tradegood_production_per_hour": tradegood_production_per_hour,
                "wine_consumption": wine_consumption,
                "wine_consumption_gross": wine_consumption_gross,
                "wine_savings": wine_savings,
                "population": population,
                "occupied_space": occupied_space,
                "max_pop": max_pop,
                "citizens": citizens,
                "free_citizens": free_citizens,
                "action_points_current": action_points_current,
                "action_points_max": action_points_max,
                "buildings": buildings,
                # N-50: city map background (the game art changes with the phase)
                "phase": safe_int(city.get("phase")),
                "is_capital": bool(city.get("isCapital")),
                # Occupation fields (present when city/port is occupied by an enemy)
                "city_occupied": city.get("cityOccupied") or None,
                "harbour_occupied": city.get("harbourOccupied") or None,
                "occupier_id": city.get("occupierId") or None,
                "occupier_name": city.get("occupierName") or None,
                "port_controller_id": city.get("portControllerId") or None,
                "port_controller_name": city.get("portControllerName") or None,
            }

        except json.JSONDecodeError as e:
            logger.warning("JSON parse error for city %d: %s", city_id, e)
            return None
        except Exception as e:
            logger.warning("Failed to fetch city %d: %s", city_id, e)
            return None

    def _fetch_townhall_metrics(
        self,
        *,
        session: requests.Session,
        url_base: str,
        city_id: int,
        position: int,
        action_request: str,
    ) -> dict[str, int]:
        try:
            params = {
                "view": "townHall",
                "cityId": city_id,
                "position": int(position),
                "currentCityId": city_id,
                "backgroundView": "city",
            }
            if action_request:
                params["actionRequest"] = action_request
            html = session.get(url_base, params=params, timeout=30).text
            state = parse_townhall_state(html)
            return {
                "occupied_space": int(state.occupied_space or 0),
                "max_inhabitants": int(state.max_inhabitants or 0),
                "action_points_available": int(state.action_points_available or 0),
                "action_points_max": int(state.action_points_max or 0),
            }
        except Exception as exc:
            logger.debug("Could not fetch town hall metrics for city %d: %s", city_id, exc)
            return {}

    # ══════════════════════════════════════════════════════════════════
    # MILITARY DATA
    # ══════════════════════════════════════════════════════════════════

    def _fetch_military_data(
        self,
        session: requests.Session,
        url_base: str,
        homepage_html: str,
        city_ids: list[dict],
        cities_data: list[dict] | None = None,
    ) -> dict:
        """Fetch military units from cityMilitary view for each city.

        Returns aggregated totals plus a per-city breakdown.
        """
        # Extract actionRequest token from homepage
        ar_match = re.search(r'actionRequest"?\s*:\s*"(.*?)"', homepage_html)
        if not ar_match:
            logger.warning("Could not find actionRequest token — skipping military")
            # nothing was read: every city is "unread", not "empty" (N-101)
            return {"troops": {}, "fleet": {}, "by_city": [], "unread_city_ids": [cid_info["id"] for cid_info in city_ids]}

        action_request = ar_match.group(1)
        all_troops: dict[str, int] = {}
        all_fleet: dict[str, int] = {}
        by_city: list[dict[str, Any]] = []
        unread: list[int] = []

        # Build set of occupied/blockaded city IDs so we fetch extra data
        occupied_ids: set[int] = set()
        if cities_data:
            for city in cities_data:
                if city.get("city_occupied") or city.get("harbour_occupied"):
                    cid_val = city.get("id")
                    try:
                        occupied_ids.add(int(cid_val))
                    except (TypeError, ValueError):
                        pass

        for cid_info in city_ids:
            cid = cid_info["id"]
            try:
                city_troops = self._fetch_military_tab(
                    session, url_base, cid, action_request, active_tab="tabUnits"
                )
                city_fleet = self._fetch_military_tab(
                    session, url_base, cid, action_request, active_tab="tabShips"
                )
                if city_troops is None or city_fleet is None:
                    # the game answered without the military view: unknown, not zero
                    unread.append(cid)
                    continue
                for name, count in city_troops.items():
                    all_troops[name] = all_troops.get(name, 0) + count
                for name, count in city_fleet.items():
                    all_fleet[name] = all_fleet.get(name, 0) + count

                occupation_forces: list[dict] = []
                blockade_forces: list[dict] = []
                if cid in occupied_ids:
                    occ = self._fetch_occupation_forces(session, url_base, cid, action_request)
                    occupation_forces = occ.get("occupation_forces", [])
                    blockade_forces = occ.get("blockade_forces", [])
                    logger.info(
                        "City %d: occupation=%s blockade=%s",
                        cid, occupation_forces, blockade_forces,
                    )

                by_city.append({
                    "city_id": cid,
                    "troops": city_troops,
                    "fleet": city_fleet,
                    "occupation_forces": occupation_forces,
                    "blockade_forces": blockade_forces,
                })

            except Exception as e:
                logger.warning("Military fetch failed for city %d: %s", cid, e)
                unread.append(cid)

        if all_troops or all_fleet:
            logger.info("Military data: %d troop types, %d fleet types", len(all_troops), len(all_fleet))

        result: dict[str, Any] = {"troops": all_troops, "fleet": all_fleet, "by_city": by_city}
        if unread:
            result["unread_city_ids"] = unread
        return result

    def _fetch_occupation_forces(
        self,
        session: requests.Session,
        url_base: str,
        city_id: int,
        action_request: str,
    ) -> dict:
        """Fetch occupation/blockade forces visible in cityMilitary for occupied cities."""
        time.sleep(random.uniform(0.5, 1.2))
        try:
            # Fetch full cityMilitary template (no activeTab) to get occupation/blockade sections
            # which are outside the tab content and only appear in the full template response.
            resp = session.get(
                f"{url_base}view=cityMilitary"
                f"&cityId={city_id}&backgroundView=city&currentCityId={city_id}"
                f"&actionRequest={action_request}&ajax=1",
                timeout=30,
            )
            data = json.loads(resp.text, strict=False)
            full_html = ""
            for entry in data:
                if not isinstance(entry, list) or len(entry) < 2:
                    continue
                items = entry[1]
                if not isinstance(items, list):
                    continue
                for item in items:
                    if isinstance(item, str) and len(item) > 500:
                        full_html = item
                        break
                if full_html:
                    break
        except Exception as e:
            logger.warning("Failed to fetch occupation forces for city %d: %s", city_id, e)
            return {}
        if not full_html:
            return {}
        return self._parse_occupation_html(full_html)

    @staticmethod
    def _parse_occupation_html(html: str) -> dict:
        """Parse 'Forças de ocupação' and 'Tropas bloqueadas' from cityMilitary HTML.

        Returns per-player, per-unit breakdown:
          {"occupation_forces": [{"player": "X", "total": N, "units": {"Hoplita": 5, ...}}], ...}
        """
        result: dict[str, list[dict]] = {"occupation_forces": [], "blockade_forces": []}

        def find_section_html(full_html: str, *keywords: str) -> str:
            for kw in keywords:
                m = re.search(
                    rf'(?:<h[1-6][^>]*>|<[^>]+class="[^"]*header[^"]*"[^>]*>)[^<]*{re.escape(kw)}',
                    full_html, re.IGNORECASE,
                )
                if m:
                    rest = full_html[m.end():]
                    next_h = re.search(r'<h[1-6][^>]*>', rest)
                    return rest[:next_h.start()] if next_h else rest[:6000]
            return ""

        def parse_section_forces(section_html: str) -> list[dict]:
            if not section_html:
                return []
            text_only = re.sub(r'<[^>]+>', ' ', section_html)
            if re.search(r'não existe|nenhuma|no units|keine', text_only, re.IGNORECASE):
                return []

            player_forces: dict[str, dict] = {}

            for table_html in re.findall(r'<table[^>]*>(.*?)</table>', section_html, re.DOTALL):
                # Extract ordered unit names from header tooltips
                unit_names: list[str] = []
                header_html = ""
                thead_m = re.search(r'<thead[^>]*>(.*?)</thead>', table_html, re.DOTALL)
                if thead_m:
                    header_html = thead_m.group(1)
                else:
                    title_row_m = re.search(
                        r'<tr[^>]+class="[^"]*title_img_row[^"]*"[^>]*>(.*?)</tr>',
                        table_html,
                        re.DOTALL,
                    )
                    if title_row_m:
                        header_html = title_row_m.group(1)
                if header_html:
                    for name_raw in re.findall(
                        r'<div[^>]+class="(?:army|fleet)\s+s\d+"[^>]*>.*?'
                        r'<div[^>]+class="tooltip"[^>]*>(.*?)</div>',
                        header_html,
                        re.DOTALL,
                    ):
                        unit_name = re.sub(r'<[^>]+>', '', name_raw).strip()
                        if unit_name:
                            unit_names.append(unit_name)

                # Parse rows: first cell = player name, rest = counts
                tbody_m = re.search(r'<tbody[^>]*>(.*?)</tbody>', table_html, re.DOTALL)
                body_html = tbody_m.group(1) if tbody_m else table_html

                for row in re.findall(r'<tr[^>]*>(.*?)</tr>', body_html, re.DOTALL):
                    cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL)
                    if not cells:
                        continue
                    clean = [re.sub(r'<[^>]+>', '', c).strip().replace('\xa0', '') for c in cells]
                    player = clean[0].strip()
                    if (
                        not player
                        or re.match(r'^[\d\s,./\-]+$', player)
                        or player.lower() in {"player", "jogador"}
                    ):
                        continue

                    if player not in player_forces:
                        player_forces[player] = {"total": 0, "units": {}}

                    for i, raw in enumerate(clean[1:]):
                        try:
                            count = int(raw.strip().replace(',', '').replace('.', ''))
                        except ValueError:
                            count = 0
                        if count <= 0:
                            continue
                        name = unit_names[i] if i < len(unit_names) else f"Unidade {i + 1}"
                        player_forces[player]["units"][name] = (
                            player_forces[player]["units"].get(name, 0) + count
                        )
                        player_forces[player]["total"] += count

            return [
                {"player": p, "total": d["total"], "units": d["units"]}
                for p, d in player_forces.items()
            ]

        occ_html = find_section_html(html, "ocupação", "occupation force", "Besatzungstruppen")
        blk_html = find_section_html(html, "bloqueadas", "blockade", "Blockierende")
        result["occupation_forces"] = parse_section_forces(occ_html)
        result["blockade_forces"] = parse_section_forces(blk_html)
        return result

    def _fetch_military_tab(
        self,
        session: requests.Session,
        url_base: str,
        city_id: int,
        action_request: str,
        active_tab: str,
    ) -> dict[str, int]:
        """Fetch and parse a single military tab for one city."""
        time.sleep(random.uniform(0.5, 1.2))
        resp = session.get(
            f"{url_base}view=cityMilitary&activeTab={active_tab}"
            f"&cityId={city_id}&backgroundView=city&currentCityId={city_id}"
            f"&currentTab={'multiTab2' if active_tab == 'tabShips' else 'multiTab1'}"
            f"&actionRequest={action_request}&ajax=1",
            timeout=30,
        )
        data = json.loads(resp.text, strict=False)
        full_html = data[1][1][1] if len(data) > 1 and len(data[1]) > 1 else ""
        if not full_html:
            # N-101: no military view in the answer. A city with no units still gets the view
            # (an empty table), so this is "could not read", never "zero units".
            return None

        troops, fleet = self._parse_military_html(full_html)
        if active_tab == "tabShips":
            return fleet
        return troops

    @staticmethod
    def _parse_military_html(html: str) -> tuple[dict[str, int], dict[str, int]]:
        """Parse unit names and amounts from cityMilitary HTML."""
        troops: dict[str, int] = {}
        fleet: dict[str, int] = {}

        # Newer Ikariam markup renders unit icons in a header row and counts
        # in a separate row, so parse those columns positionally first.
        table_matches = re.findall(
            r'<table[^>]+class="[^"]*militaryList[^"]*"[^>]*>(.*?)</table>',
            html,
            re.DOTALL,
        )
        if table_matches:
            for table_html in table_matches:
                headers = re.findall(
                    r'<th[^>]*>\s*<div[^>]+class="(?:army|fleet)\s+(s\d+)"[^>]*>.*?'
                    r'<div[^>]+class="tooltip"[^>]*>(.*?)</div>',
                    table_html,
                    re.DOTALL,
                )
                count_row_match = re.search(
                    r'<tr[^>]+class="count"[^>]*>(.*?)</tr>',
                    table_html,
                    re.DOTALL,
                )
                if headers and count_row_match:
                    count_cells = re.findall(
                        r"<td[^>]*>(.*?)</td>",
                        count_row_match.group(1),
                        re.DOTALL,
                    )
                    if len(count_cells) >= len(headers) + 1:
                        for (css_class, unit_name_raw), td_content in zip(headers, count_cells[1:]):
                            unit_name = re.sub(r"<[^>]+>", "", unit_name_raw).strip()
                            raw = re.sub(r"<[^>]+>", "", td_content).strip().replace("\xa0", "")
                            if not unit_name or not raw or raw == "-":
                                continue
                            try:
                                amount = int(raw.replace(",", "").replace(".", ""))
                            except ValueError:
                                continue
                            if amount <= 0:
                                continue
                            try:
                                class_num = int(css_class[1:])
                            except (ValueError, IndexError):
                                continue
                            if 200 <= class_num < 300:
                                fleet[unit_name] = fleet.get(unit_name, 0) + amount
                            elif 300 <= class_num < 400:
                                troops[unit_name] = troops.get(unit_name, 0) + amount

            if troops or fleet:
                return troops, fleet

        # Fallback for older row-based markup.
        for row in re.split(r"<tr[^>]*>", html):
            army_match = re.search(
                r'<div[^>]+class="army\s+(s\d+)"[^>]*>.*?'
                r'<div[^>]+class="tooltip"[^>]*>(.*?)</div>',
                row, re.DOTALL,
            )
            if not army_match:
                continue

            css_class = army_match.group(1).strip()
            unit_name = re.sub(r"<[^>]+>", "", army_match.group(2)).strip()

            if not unit_name:
                continue

            # Find amount: first <td> with a numeric value in this row
            amount = 0
            for td_content in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL):
                raw = re.sub(r"<[^>]+>", "", td_content).strip().replace("\xa0", "")
                if not raw or raw == "-":
                    continue
                try:
                    amount = int(raw.replace(",", "").replace(".", ""))
                    break
                except ValueError:
                    continue

            if amount <= 0:
                continue

            # Classify: s2XX = fleet, s3XX = troops
            try:
                class_num = int(css_class[1:])
                if 200 <= class_num < 300:
                    fleet[unit_name] = fleet.get(unit_name, 0) + amount
                elif 300 <= class_num < 400:
                    troops[unit_name] = troops.get(unit_name, 0) + amount
            except (ValueError, IndexError):
                logger.debug("Unknown unit CSS class: %s (name=%s)", css_class, unit_name)

        return troops, fleet

    # ══════════════════════════════════════════════════════════════════
    # HELPERS  (resolve_credentials is now on BaseRunner)
    # ══════════════════════════════════════════════════════════════════
