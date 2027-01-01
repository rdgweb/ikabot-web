"""Trocar Favor (N-457): the favor the shrine does not need buys the prizes the user chose, in the user's order."""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from runners.favor_choice import BOOST_GOOD, GOODS, city_for, next_trade, reserve_for

logger = logging.getLogger(__name__)

MAX_TRADES = 12
FALLBACK_SECONDS = 4 * 3600
LONGEST_WAIT = 24 * 3600
_STOCK = {"wood": "resource", "wine": "1", "marble": "2", "crystal": "3", "sulfur": "4"}
_REASON = {"lacking": "estava faltando", "order": "sua ordem", "near_limit": "favor perto do limite"}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def rewards_for_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    """What the hub's form shows. A block that is only of the city read does not count."""
    now = datetime.now(timezone.utc)
    return {"read_at": now.isoformat(), "prizes": [
        {"key": key, "name": p["name"], "cost": p["cost"], "amount": p["amount"],
         "ready_at": (now + timedelta(seconds=p["wait"])).isoformat() if p.get("wait") else ""}
        for key, p in (state.get("prizes") or {}).items()]}


def room_in(city: dict[str, Any], good: str) -> int | None:
    """Free space of a good in a city; None = not read."""
    raw = _STOCK[good]
    room = (city.get("max_resources") or {}).get(raw)
    return None if room is None else max(0, _to_int(room) - _to_int((city.get("current_resources") or {}).get(raw)))


def receiver(good: str, amount: int, cities: list[dict[str, Any]], lacking: dict[str, dict[str, int]]) -> str:
    """The city that asks for the good: the one lacking most, else the one with least of it; always with room."""
    fits = [c for c in cities if (room := room_in(c, good)) is None or room >= amount]
    if not fits:
        return ""
    need = lambda c: _to_int((lacking.get(str(c.get("id"))) or {}).get(good))
    have = lambda c: _to_int((c.get("current_resources") or {}).get(_STOCK[good]))
    return str(min(fits, key=lambda c: (-need(c), have(c))).get("id") or "")


def next_run_seconds(snapshot: dict[str, Any], now: datetime | None = None) -> int:
    """Right after the next collection of the daily tasks' favor; without one, about every 4 h."""
    now = now or datetime.now(timezone.utc)
    daily = (snapshot.get("base_snapshot") or {}).get("daily_login_state") or {}
    try:
        at = datetime.fromisoformat(str(daily.get("updated_at") or ""))
        left = int((at - now).total_seconds()) + _to_int(daily.get("next_delay_seconds"))
    except (TypeError, ValueError):
        left = 0
    if 600 <= left <= LONGEST_WAIT:
        return left + random.randint(180, 600)
    return int(FALLBACK_SECONDS * random.uniform(0.9, 1.1))


@register_runner(39)
class TradeFavorRunner(BaseRunner):
    """Action 39. Every trade is confirmed by reading the tab again; what is not confirmed is not repeated."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid, aid, ga_id = job["job_id"], job["account_id"], job.get("game_account_id")
        inputs = dict(job.get("inputs") or {})
        order = [k.strip() for k in str(inputs.get("prefer") or "").split(",") if k.strip()]
        if not ga_id or not order:
            self.log(jid, "error", "Nenhuma recompensa escolhida")
            return RunnerResult(success=False, data={"error": "missing_choice"})
        snapshot = self.hub.get_snapshot(game_account_id=ga_id) or {}
        cities = [c for c in snapshot.get("cities") or [] if isinstance(c, dict) and c.get("id")]
        if not cities:
            self.ensure_status_refresh(jid, game_account_id=ga_id)
            return RunnerResult(success=True, reschedule_seconds=900, reschedule_inputs=inputs, data={"status": "waiting_snapshot"})
        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        home = next((c for c in cities if c.get("is_capital")), cities[0])
        state = client.get_favor_rewards(int(home["id"]))
        at_city = str(home["id"])
        trades: list[dict[str, Any]] = []
        if self._know_shrine(jid, client, cities):
            state, at_city, trades = self._trade(jid, ga_id, client, state, at_city, cities, order, inputs)
        self.save_game_client(ga_id, client)
        self._persist(jid, aid, ga_id, state)

        waits = [p["wait"] for k in order if (p := state["prizes"].get(k)) and p.get("wait")]
        offered = [k for k in order if k in state["prizes"]]
        delay = next_run_seconds(snapshot)
        if offered and len(waits) == len(offered):        # all recharging: nothing to do before the first is back
            delay = max(delay, min(LONGEST_WAIT, min(waits) + random.randint(180, 900)))
        self.log(jid, "info", f"Trocar Favor concluido: trocas={len(trades)} | favor={state['favor']} | proxima em {delay}s")
        return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs=inputs,
                            data={"status": "done", "trades": trades, "favor": state["favor"]})

    def _know_shrine(self, jid: str, client, cities: list[dict[str, Any]]) -> bool:
        """The favor to keep comes from the gods in use. An account with a shrine never read is read now; if that
        fails, nothing is traded this time."""
        for city in cities:
            for building in city.get("buildings") or []:
                if not isinstance(building, dict) or building.get("building") != "shrineOfOlympus":
                    continue
                if (city.get("shrine_state") or {}).get("gods"):
                    return True
                try:
                    city["shrine_state"] = client.get_shrine_state(int(city["id"]), _to_int(building.get("position")))
                except Exception as exc:
                    self.log(jid, "warn", f"Santuario nao lido, nenhum favor gasto agora: {exc}")
                    return False
                return True
        return True

    def _cities_now(self, jid: str, ga_id: str) -> tuple[dict[str, dict[str, int]], set[str]] | None:
        """(what each city lacks, the temporary colonies of the piracy): what goes to one of these is lost with it (N-459)."""
        try:
            told = self.hub.get_construction_reservations(game_account_id=ga_id, lacking=True)
            return told.get("lacking") or {}, {str(c) for c in told.get("temporary") or []}
        except Exception as exc:
            self.log(jid, "warn", f"Nao foi possivel ver as cidades no hub, nenhum favor gasto agora: {exc}")
            return None

    def _trade(self, jid, ga_id, client, state, at_city, cities, order, inputs):
        ceiling = _to_int(inputs.get("favor_ceiling"), 2200)
        raw = inputs.get("favor_reserve")
        fixed = None if raw in (None, "") else _to_int(raw)
        now = self._cities_now(jid, ga_id)
        if now is None:
            return state, at_city, []
        by_city = now[0] if inputs.get("lacking_first", True) else {}
        cities = [c for c in cities if str(c["id"]) not in now[1]]
        lacking: dict[str, int] = {}
        for goods in by_city.values():
            for good, amount in goods.items():
                lacking[good] = lacking.get(good, 0) + _to_int(amount)
        order, trades = list(order), []
        for _ in range(MAX_TRADES):
            favor = state["favor"]
            reserve = reserve_for(favor, ceiling, fixed, cities)
            # the button of a production bonus is off outside its cities: asked again from the right one
            prizes = {k: {**p, "blocked": "" if p["blocked"] == "city" and k in BOOST_GOOD and city_for(k, cities) else p["blocked"]}
                      for k, p in state["prizes"].items()}
            to = {k: receiver(k, prizes[k]["amount"], cities, by_city) for k in order if k in GOODS and k in prizes}
            key, reason = next_trade(favor=favor, reserve=reserve, ceiling=ceiling, order=order, prizes=prizes, lacking=lacking,
                                     room={k: 0 for k, city in to.items() if not city})
            if not key:
                self.log(jid, "info", f"Favor {favor} | guardado {reserve} | livre {max(0, favor - reserve)} | "
                         + ("juntando para a próxima" if reason == "saving" else "nenhuma escolhida disponível agora"))
                break
            city = to.get(key) or (city_for(key, cities) if state["prizes"][key]["blocked"] == "city" else at_city)
            if city != at_city:
                time.sleep(random.uniform(1.0, 2.5))
                state, at_city = client.get_favor_rewards(int(city)), city
            prize = state["prizes"].get(key) or {}
            if not prize or prize["blocked"] or prize["cost"] > state["favor"] - reserve:
                order.remove(key)
                continue
            time.sleep(random.uniform(1.5, 4.0))
            before = state
            client.redeem_favor_reward(int(at_city), prize["id"])
            state = client.get_favor_rewards(int(at_city))
            name = f"{prize['amount']} {prize['name']}" if prize["amount"] > 1 else prize["name"]
            if state["favor"] > before["favor"] - prize["cost"]:
                self.log(jid, "warn", f"{name}: o jogo nao confirmou a troca (favor {before['favor']} -> {state['favor']}); sem nova tentativa agora")
                break
            place = next((str(c.get("name") or "") for c in cities if str(c["id"]) == at_city), at_city)
            arrived = state["stock"].get(key, 0) - before["stock"].get(key, 0) if key in GOODS else None
            self.log(jid, "info", f"Favor trocado: {name} por {prize['cost']} ({_REASON[reason]})"
                     + (f" | {place}: +{arrived}" if arrived is not None else "") + f" | favor {state['favor']}")
            trades.append({"key": key, "name": prize["name"], "amount": prize["amount"], "cost": prize["cost"],
                           "reason": reason, "city_id": at_city, "arrived": arrived})
            lacking[key] = max(0, lacking.get(key, 0) - prize["amount"])
            order.remove(key)                               # once every 7 days
        return state, at_city, trades

    def _persist(self, jid: str, aid: str, ga_id: str, state: dict[str, Any]) -> None:
        try:
            snapshot = self.hub.get_snapshot(game_account_id=ga_id) or {}
            base = {**(snapshot.get("base_snapshot") or {}), "current_favor": state["favor"], "favor_rewards": rewards_for_snapshot(state)}
            self.hub.update_snapshot(aid, {"base_snapshot": base, "cities": snapshot.get("cities") or [],
                                           "military": snapshot.get("military") or {}, "source_job_id": jid}, game_account_id=ga_id)
        except Exception as exc:
            self.log(jid, "warn", f"Nao foi possivel guardar as recompensas: {exc}")
