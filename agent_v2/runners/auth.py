"""Authentication runners — login and daily-login bonus."""

from __future__ import annotations

import logging
import random
from datetime import datetime, timezone
from typing import Any

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult

logger = logging.getLogger(__name__)

DAILY_LOGIN_INTERVAL = 24 * 3600
DAILY_MIN_DELAY = 10 * 60
DAILY_EXTRA_MARGIN_MINUTES = 60     # drawn on top of the margin after the reset
DAILY_LAST_SWEEP_SPREAD_MINUTES = 45   # the last sweep of the day, up to this much earlier


def _next_daily_delay(
    reset_in: int,
    *,
    sweep_interval_hours: int,
    sweep_before_reset_minutes: int,
    reschedule_margin_minutes: int,
    fallback_interval_hours: int,
) -> tuple[int, str]:
    """Seconds until the next daily-login run and its kind.

    "sweep": mid-day pass that only collects task favor (every
    sweep_interval_hours, the last one sweep_before_reset_minutes before the
    reset) -- tasks finished during the day are lost at the reset otherwise.
    "reset": first run of the next cycle (sends the daily bonus).
    "fallback": the game gave no countdown.
    """
    if reset_in <= 0:
        delay = fallback_interval_hours * 3600
        if sweep_interval_hours > 0:
            delay = min(delay, sweep_interval_hours * 3600)
        return max(DAILY_MIN_DELAY, delay), "fallback"
    if sweep_interval_hours > 0:
        last_sweep_in = reset_in - sweep_before_reset_minutes * 60
        if last_sweep_in >= DAILY_MIN_DELAY:
            return min(sweep_interval_hours * 3600, last_sweep_in), "sweep"
    return max(DAILY_MIN_DELAY, reset_in + reschedule_margin_minutes * 60), "reset"


@register_runner(1)
class LoginRunner(BaseRunner):
    """Authenticate an account and cache the session.

    Inputs:
        server   — game server hostname (e.g. ``s1-br.ikariam.gameforge.com``)
        email    — account e-mail
        password — account password
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        inputs = job.get("inputs", {})

        self.log(jid, "info", f"Starting login for account {aid}")

        try:
            client = self.get_game_session(aid)

            # TODO: call client.login(server, email, password)
            # server   = inputs["server"]
            # email    = inputs["email"]
            # password = inputs["password"]
            # client.login(server, email, password)

            self.save_game_session(aid, client)
            self.log(jid, "info", "Login successful")

            return RunnerResult(success=True)

        except Exception as exc:
            self.log(jid, "error", f"Login failed: {exc}")
            self.sessions.invalidate(aid)
            return RunnerResult(success=False, data={"error": str(exc)})


def _drawn_daily_delay(delay: int, kind: str, *, reset_in: int = 0, sweep_before_reset_minutes: int = 30,
                       reschedule_margin_minutes: int = 15) -> int:
    """Draws the next daily login, so each account keeps its own times, with as many logins a day as the fixed ones.

    After the reset: up to DAILY_EXTRA_MARGIN_MINUTES more. A collecting sweep: 85-115% of the interval; when the last
    one before the reset would come too soon after it, it goes straight to that last one, itself up to
    DAILY_LAST_SWEEP_SPREAD_MINUTES earlier; a run inside that window was the last one. No countdown from the game: 90-110%."""
    if not delay:
        return delay
    last_in = reset_in - sweep_before_reset_minutes * 60 if reset_in > 0 else delay
    if kind == "sweep" and last_in <= DAILY_LAST_SWEEP_SPREAD_MINUTES * 60:
        delay, kind = reset_in + reschedule_margin_minutes * 60, "reset"
    if kind == "reset":
        drawn = delay + random.randint(0, DAILY_EXTRA_MARGIN_MINUTES * 60)
    elif kind == "sweep":
        drawn = int(delay * random.uniform(0.85, 1.15))
        if last_in - drawn < delay // 2:
            drawn = last_in - random.randint(0, min(DAILY_LAST_SWEEP_SPREAD_MINUTES * 60, max(0, last_in // 4)))
    else:
        drawn = int(delay * random.uniform(0.9, 1.1))
    return max(DAILY_MIN_DELAY, drawn)


@register_runner(6)
class DailyLoginRunner(BaseRunner):
    """Collect daily login bonus, daily-task favor and ambrosia fountain."""

    def _get_snapshot(self, game_account_id: str) -> dict[str, Any] | None:
        try:
            return self.hub.get_snapshot(game_account_id=game_account_id)
        except Exception:
            return None

    def _city_name_from_snapshot(self, snapshot: dict[str, Any] | None, city_id: int) -> str:
        for city in (snapshot or {}).get("cities") or []:
            if str(city.get("id") or "") == str(city_id):
                return str(city.get("name") or city_id)
        return str(city_id)

    def _read_favor_rewards(self, jid: str, client, snapshot: dict[str, Any] | None, city_id: int) -> dict[str, Any] | None:
        """N-457: the account's list of prizes, once a week, so Trocar Favor opens with what the account has."""
        known = ((snapshot or {}).get("base_snapshot") or {}).get("favor_rewards") or {}
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(str(known.get("read_at") or ""))).days < 7:
                return None
        except (TypeError, ValueError):
            pass
        if not snapshot:
            return None
        try:
            from runners.favor import rewards_for_snapshot

            return rewards_for_snapshot(client.get_favor_rewards(city_id))
        except Exception as exc:
            self.log(jid, "warn", f"Recompensas do favor nao lidas: {exc}")
            return None

    def _persist_daily_state(
        self,
        *,
        job_id: str,
        account_id: str,
        game_account_id: str,
        snapshot: dict[str, Any] | None,
        daily_state: dict[str, Any],
        bonus_city_id: int,
        bonus_city_name: str,
        collect_favor: bool,
        collect_fountain: bool,
        collected_task_ids: list[int],
        fountain_collected: bool,
        next_delay: int,
        favor_rewards: dict[str, Any] | None = None,
    ) -> None:
        if not snapshot:
            return
        try:
            base_snapshot = dict(snapshot.get("base_snapshot") or {})
            cities = [dict(city) for city in (snapshot.get("cities") or [])]
            military = snapshot.get("military") or {}
            now_iso = datetime.now(timezone.utc).isoformat()
            daily_payload = {
                "bonus_city_id": bonus_city_id,
                "bonus_city_name": bonus_city_name,
                "current_favor": int(daily_state.get("current_favor") or 0),
                "favor_limit": int(daily_state.get("favor_limit") or 2500),
                "tasks_done": int(daily_state.get("tasks_done") or 0),
                "tasks_count": int(daily_state.get("tasks_count") or 0),
                "collectible_tasks_count": int(daily_state.get("collectible_tasks_count") or 0),
                "countdown_seconds": int(daily_state.get("countdown_seconds") or 0),
                "countdown_end_at": str(daily_state.get("countdown_end_at") or ""),
                "collect_favor": bool(collect_favor),
                "collect_fountain": bool(collect_fountain),
                "collected_task_ids": list(collected_task_ids),
                "fountain_collected": bool(fountain_collected),
                "tasks": list(daily_state.get("tasks") or []),
                "updated_at": now_iso,
                "next_delay_seconds": int(next_delay or 0),
            }
            base_snapshot["daily_login_state"] = daily_payload
            base_snapshot["current_favor"] = daily_payload["current_favor"]
            if favor_rewards:
                base_snapshot["favor_rewards"] = favor_rewards

            for city in cities:
                if str(city.get("id") or "") == str(bonus_city_id):
                    city["daily_login_bonus_city"] = True
                if city.get("shrine_state"):
                    shrine_state = dict(city.get("shrine_state") or {})
                    shrine_state["current_favor"] = daily_payload["current_favor"]
                    shrine_state["updated_at"] = now_iso
                    city["shrine_state"] = shrine_state
                    city["current_favor"] = daily_payload["current_favor"]

            self.hub.update_snapshot(
                account_id,
                {
                    "base_snapshot": base_snapshot,
                    "cities": cities,
                    "military": military,
                    "source_job_id": job_id,
                },
                game_account_id=game_account_id,
            )
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel persistir estado do login diario: {exc}")

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = dict(job.get("inputs") or {})

        self.log(jid, "info", f"Collecting daily login bonus for account {aid}")

        try:
            if not ga_id:
                return RunnerResult(success=False, data={"error": "missing_game_account"})

            bonus_city_id = int(inputs.get("city") or inputs.get("bonus_city_id") or 0)
            if not bonus_city_id:
                return RunnerResult(success=False, data={"error": "missing_city"})

            collect_favor = bool(inputs.get("collect_favor", True))
            collect_fountain = bool(inputs.get("collect_fountain", True))
            fallback_interval_hours = max(1, int(inputs.get("fallback_interval_hours") or 24))
            reschedule_margin_minutes = max(0, int(inputs.get("reschedule_margin_minutes") or 15))
            sweep_interval_hours = max(0, int(inputs.get("sweep_interval_hours", 4) or 0))
            sweep_before_reset_minutes = max(0, int(inputs.get("sweep_before_reset_minutes", 30) or 0))

            snapshot = self._get_snapshot(ga_id)
            bonus_city_name = self._city_name_from_snapshot(snapshot, bonus_city_id)

            creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
            if not creds:
                return RunnerResult(success=False, data={"error": "missing_credentials"})

            client = self.get_or_login_game_client(jid, aid, ga_id, creds)

            before_state = client.get_daily_tasks_state(bonus_city_id)
            self.log(
                jid,
                "info",
                (
                    f"Daily tasks: cidade={before_state.get('city_name') or bonus_city_name} "
                    f"| favor={before_state.get('current_favor', 0)}/{before_state.get('favor_limit', 2500)} "
                    f"| tarefas={before_state.get('tasks_done', 0)}/{before_state.get('tasks_count', 0)} "
                    f"| coletaveis={before_state.get('collectible_tasks_count', 0)}"
                ),
            )

            # The game's enddate identifies the current daily cycle; the bonus is
            # sent once per cycle, the later passes only collect task favor.
            cycle_key = str(before_state.get("countdown_end_at") or "")
            if cycle_key and str(inputs.get("bonus_cycle_end_at") or "") == cycle_key:
                self.log(jid, "info", "Passada de coleta: bonus diario ja enviado neste ciclo")
            else:
                client.collect_daily_login_bonus(bonus_city_id)
                self.log(jid, "info", f"Bonus diario enviado para {before_state.get('city_name') or bonus_city_name}")
                if cycle_key:
                    inputs["bonus_cycle_end_at"] = cycle_key

            collected_task_ids: list[int] = []
            state = before_state
            if collect_favor:
                while True:
                    collectible = [task for task in (state.get("tasks") or []) if task.get("collectible")]
                    if not collectible:
                        break
                    if int(state.get("current_favor") or 0) >= int(state.get("favor_limit") or 2500):
                        self.log(
                            jid, "info",
                            f"Favor cheio; {len(collectible)} tarefa(s) pendente(s) -- nova tentativa na proxima passada",
                        )
                        break
                    task = collectible[0]
                    task_id = int(task.get("task_id") or 0)
                    if not task_id:
                        break
                    client.collect_daily_task_favor(bonus_city_id, task_id)
                    collected_task_ids.append(task_id)
                    self.log(jid, "info", f"Favor recolhido da task {task_id}: {task.get('name')}")
                    state = client.get_daily_tasks_state(bonus_city_id)

            fountain_collected = False
            overview = None
            if collect_fountain:
                overview = client.get_daily_city_overview(bonus_city_id)
                if overview.get("ambrosia_fountain_active"):
                    client.collect_ambrosia_fountain(bonus_city_id)
                    fountain_collected = True
                    self.log(jid, "info", "Fonte de ambrosia coletada")
                else:
                    self.log(jid, "info", "Fonte de ambrosia nao estava ativa")

            # Cineteatro: coleta e manual (ad-gate). So avisa no Telegram quando
            # disponivel, no maximo 1x por ciclo de reset (dedup por data UTC).
            if overview is None:
                overview = client.get_daily_city_overview(bonus_city_id)
            cinema_active = bool(overview.get("city_cinema_active"))

            final_state = client.get_daily_tasks_state(bonus_city_id)
            # N-104: every run tells the hub whether the cinema has a session and when the game
            # day turns. The hub sends ONE message a day for all the accounts, an hour before
            # that; an account whose session is gone by then leaves the list.
            try:
                self.hub.send_notification(
                    event="cinema_available",
                    game_account_id=ga_id,
                    account_id=aid,
                    title="Cineteatro disponivel",
                    body="",
                    agent_name=str(job.get("agent") or ""),
                    metadata={
                        "available": cinema_active,
                        "reset_in_seconds": int(final_state.get("countdown_seconds") or 0),
                        "city_name": str(before_state.get("city_name") or bonus_city_name or ""),
                    },
                )
                if cinema_active:
                    self.log(jid, "info", "Cineteatro disponivel — entra no resumo diario do Telegram")
            except Exception as exc:
                self.log(jid, "warn", f"Falha ao informar o estado do cineteatro: {exc}")
            reset_in = int(final_state.get("countdown_seconds") or 0)
            next_delay, next_kind = _next_daily_delay(
                reset_in,
                sweep_interval_hours=sweep_interval_hours,
                sweep_before_reset_minutes=sweep_before_reset_minutes,
                reschedule_margin_minutes=reschedule_margin_minutes,
                fallback_interval_hours=fallback_interval_hours,
            )
            next_delay = _drawn_daily_delay(next_delay, next_kind, reset_in=reset_in,
                                            sweep_before_reset_minutes=sweep_before_reset_minutes,
                                            reschedule_margin_minutes=reschedule_margin_minutes)

            favor_rewards = self._read_favor_rewards(jid, client, snapshot, bonus_city_id)
            self._persist_daily_state(
                job_id=jid,
                account_id=aid,
                game_account_id=ga_id,
                snapshot=snapshot,
                daily_state=final_state,
                bonus_city_id=bonus_city_id,
                bonus_city_name=before_state.get("city_name") or bonus_city_name,
                collect_favor=collect_favor,
                collect_fountain=collect_fountain,
                collected_task_ids=collected_task_ids,
                fountain_collected=fountain_collected,
                next_delay=next_delay,
                favor_rewards=favor_rewards,
            )

            self.save_game_session(ga_id, client)
            self.log(
                jid,
                "info",
                (
                    f"Login diario concluido: favor={final_state.get('current_favor', 0)}/{final_state.get('favor_limit', 2500)} "
                    f"| tarefas={final_state.get('tasks_done', 0)}/{final_state.get('tasks_count', 0)} "
                    f"| coletadas={len(collected_task_ids)} | pendentes={int(final_state.get('collectible_tasks_count') or 0)} "
                    f"| proxima={'passada de coleta' if next_kind == 'sweep' else 'apos o reset'} em {next_delay}s"
                ),
            )

            return RunnerResult(
                success=True,
                reschedule_seconds=next_delay,
                reschedule_inputs=inputs,
                data={
                    "city_id": bonus_city_id,
                    "city_name": before_state.get("city_name") or bonus_city_name,
                    "current_favor": int(final_state.get("current_favor") or 0),
                    "favor_limit": int(final_state.get("favor_limit") or 2500),
                    "tasks_done": int(final_state.get("tasks_done") or 0),
                    "tasks_count": int(final_state.get("tasks_count") or 0),
                    "collectible_tasks_count": int(final_state.get("collectible_tasks_count") or 0),
                    "collected_task_ids": collected_task_ids,
                    "fountain_collected": fountain_collected,
                    "next_delay_seconds": next_delay,
                    "next_run_kind": next_kind,
                },
            )

        except Exception as exc:
            self.log(jid, "error", f"Daily login failed: {exc}")
            retry = random.randint(45 * 60, 90 * 60)
            self.log(jid, "warn", "Login diario: falha; nova tentativa em %ss (sorteado)" % retry)
            return RunnerResult(
                success=False,
                reschedule_seconds=retry,
                reschedule_inputs=inputs,
                data={"error": str(exc)},
            )
