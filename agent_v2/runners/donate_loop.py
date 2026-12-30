"""Runner: donation loop executed as a single cycle plus reschedule."""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from services.donation_automation import (
    NO_STOCK_RETRY_SECONDS,
    RETRY_BUFFER_SECONDS,
    build_modify_production_inputs,
    FREE_SEEN_KEY,
    free_fast,
    free_left,
    free_fast_until,
    free_wake_delay,
    is_quantity_refused,
    plan_with_free_balance,
)
from services.island_donation import (
    clean_number,
    extract_city_data,
    fetch_city_context,
    fetch_donation_project_state,
    fetch_global_gold,
    fetch_worker_baseline,
)

logger = logging.getLogger(__name__)

DONATION_TYPE_MAP = {
    "wood": "resource",
    "resource": "resource",
    "tradegood": "tradegood",
}


EXPANSION_STARTED = "encontra em expans"          # "A sua Pedreira se encontra em expansão."


@register_runner(1006)
@register_runner(902)
class DonateLoopRunner(BaseRunner):
    """Run one donation cycle and schedule the next one."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        city_id = str(inputs.get("city_id", "")).strip()
        city_name = str(inputs.get("city_name") or city_id).strip() or city_id
        donation_type = DONATION_TYPE_MAP.get(str(inputs.get("donation_type", "")).strip().lower())
        method = self._to_int(inputs.get("donation_method"), 3)
        method_value = self._to_int(inputs.get("method_value"), 1)
        interval_minutes = max(1, self._to_int(inputs.get("interval_minutes"), 24 * 60))
        random_wait_minutes = max(0, self._to_int(inputs.get("random_wait_minutes"), 60))
        carry_over_amount = max(0, self._to_int(inputs.get("carry_over_amount"), 0))
        target_level = max(0, self._to_int(inputs.get("target_level"), 0))

        if not city_id:
            self.log(jid, "error", "city_id nao informado")
            return RunnerResult(success=False, data={"error": "missing_city_id"})
        if not donation_type:
            self.log(jid, "error", f"donation_type invalido: {inputs.get('donation_type')!r}")
            return RunnerResult(success=False, data={"error": "invalid_donation_type"})
        if method not in (1, 2, 3):
            self.log(jid, "error", f"donation_method invalido: {method}")
            return RunnerResult(success=False, data={"error": "invalid_donation_method"})
        if method_value <= 0:
            self.log(jid, "error", f"method_value invalido: {method_value}")
            return RunnerResult(success=False, data={"error": "invalid_method_value"})

        target_label = "floresta" if donation_type == "resource" else "bem de luxo"
        base_delay = interval_minutes * 60
        if random_wait_minutes > 0:
            base_delay += random.randint(0, random_wait_minutes * 60)

        self.log(
            jid,
            "info",
            (
                f"Loop de doacao: {city_name} ({city_id}) | destino={target_label} "
                f"| metodo={method} | valor={method_value} | carry_over={carry_over_amount:,} "
                f"| intervalo={interval_minutes}min | jitter_max={random_wait_minutes}min"
            ),
        )

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        donation_attempted = False
        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)
            before = fetch_donation_project_state(client, int(city_id), donation_type)
            next_inputs = self._next_inputs(inputs, carry_over_amount)
            fast_until = free_fast_until(inputs, donation_type)

            if target_level > 0 and self._target_level_reached(before, target_level):
                scheduled_job_id = self._schedule_modify_restore(
                    jid=jid,
                    current_inputs=inputs,
                    finish_at_ts=int(before.get("finish_at_ts") or 0),
                    city_id=city_id,
                    city_name=city_name,
                    client=client,
                )
                self.log(
                    jid,
                    "info",
                    f"Loop encerrado: alvo de nivel atingido | atual={before['level']} | proximo={before['next_level']} | alvo={target_level}",
                )
                return RunnerResult(
                    success=True,
                    data={
                        "city_id": city_id,
                        "city_name": city_name,
                        "island_id": before["island_id"],
                        "target_level": target_level,
                        "stopped": "target_level_reached",
                        "modify_job_id": scheduled_job_id,
                    },
                )

            if before["is_upgrading"]:
                scheduled_job_id = self._schedule_modify_restore(
                    jid=jid,
                    current_inputs=inputs,
                    finish_at_ts=int(before.get("finish_at_ts") or 0),
                    city_id=city_id,
                    city_name=city_name,
                    client=client,
                )
                if scheduled_job_id:
                    next_inputs["modify_restore_finish_at_ts"] = int(before.get("finish_at_ts") or 0)
                free_now = free_left(before, inputs)
                next_delay = free_wake_delay(base_delay, before, free_fast(before, fast_until, free_now))
                self.log(
                    jid,
                    "info",
                    (
                        f"Ciclo adiado: {target_label} em progresso | countdown={before['countdown_text'] or before['seconds_until_finish']} "
                        f"| saldo_gratis={'-' if free_now is None else f'{free_now:,}'} | proximo_em={next_delay}s"
                    ),
                )
                return RunnerResult(
                    success=True,
                    reschedule_seconds=next_delay,
                    reschedule_inputs=next_inputs,
                    data={
                        "city_id": city_id,
                        "city_name": city_name,
                        "island_id": before["island_id"],
                        "skipped": "upgrade_in_progress",
                        "finish_at_ts": before["finish_at_ts"],
                        "modify_job_id": scheduled_job_id,
                    },
                )

            baseline = fetch_worker_baseline(client, int(city_id))
            city_context = fetch_city_context(client, int(city_id))
            computed_amount = self._compute_donation_amount(
                city_context=city_context,
                before_state=before,
                method=method,
                method_value=method_value,
                interval_minutes=interval_minutes,
            )
            planned_amount = computed_amount + carry_over_amount
            # N-130: never more than the city has, keeping aside what the construction plan reserved.
            # N-283: the forest and the luxury mine both take wood.
            resource_key = "wood"
            stock = self._fetch_city_resources(city_id).get(resource_key, 0)
            reserved = self._reserved_for(jid, ga_id, city_id, resource_key)
            # N-283/N-288: the free balance (back from the graveyard) is spent first by the game; up to the level
            # chosen in the job only the balance is given, completing each level at once; above it, or once the
            # balance is over, the job's own rule goes on.
            free_balance = max(0, int(before.get("free_remaining") or 0))
            fast = free_fast(before, fast_until, free_balance)
            donation_amount, next_carry_over, from_free = plan_with_free_balance(
                planned=planned_amount, remaining=before["remaining"], stock=stock, reserved=reserved,
                cycle_amount=computed_amount, free=free_balance, fast=fast,
            )

            if donation_amount <= 0:
                no_stock = planned_amount > 0 and stock - reserved < planned_amount
                next_delay = max(60, min(base_delay, NO_STOCK_RETRY_SECONDS) if no_stock else base_delay)
                self.log(
                    jid,
                    "info",
                    f"Ciclo sem doacao: cidade={city_name} | destino={target_label} | "
                    f"motivo={'sem_estoque' if no_stock else 'sem_excedente'} | estoque={stock:,} | reservado_obras={reserved:,}",
                )
                if ga_id:
                    self.save_game_client(ga_id, client)
                return RunnerResult(
                    success=True,
                    reschedule_seconds=next_delay,
                    reschedule_inputs={**self._next_inputs(inputs, next_carry_over), FREE_SEEN_KEY: free_balance},
                    data={
                        "city_id": city_id,
                        "city_name": city_name,
                        "island_id": before["island_id"],
                        "amount": 0,
                        "skipped": True,
                    },
                )

            self.log(
                jid,
                "info",
                (
                    f"Postando doacao: planejado={planned_amount:,} | efetivo={donation_amount:,} | "
                    f"estoque={stock:,} | reservado_obras={reserved:,} | "
                    f"saldo_gratis={free_balance:,} | do_saldo_gratis={from_free:,} | "
                    f"completar_nivel={'sim' if fast else 'nao'} (ate {fast_until or '-'}) | "
                    f"faltava_antes={before['remaining']:,} | sobra_proximo={next_carry_over:,}"
                ),
            )
            donation_attempted = True
            client.donate(island_id=before["island_id"], donation_type=donation_type, amount=donation_amount)
            after = fetch_donation_project_state(client, int(city_id), donation_type)

            scheduled_job_id = ""
            if after["is_upgrading"]:
                scheduled_job_id = self._schedule_modify_restore(
                    jid=jid,
                    current_inputs=inputs,
                    finish_at_ts=int(after.get("finish_at_ts") or 0),
                    city_id=city_id,
                    city_name=city_name,
                    client=client,
                    baseline=baseline,
                )

            if target_level > 0 and self._target_level_reached(after, target_level):
                if ga_id:
                    self.save_game_client(ga_id, client)
                self.log(
                    jid,
                    "info",
                    (
                        f"Loop encerrado: alvo de nivel atingido | atual={after['level']} | "
                        f"proximo={after['next_level']} | alvo={target_level}"
                    ),
                )
                return RunnerResult(
                    success=True,
                    data={
                        "city_id": city_id,
                        "city_name": city_name,
                        "island_id": before["island_id"],
                        "donation_type": donation_type,
                        "planned_amount": planned_amount,
                        "amount": donation_amount,
                        "remaining_before": before["remaining"],
                        "remaining_after": after["remaining"],
                        "carry_over": next_carry_over,
                        "finish_at_ts": after["finish_at_ts"],
                        "modify_job_id": scheduled_job_id,
                        "target_level": target_level,
                        "stopped": "target_level_reached",
                    },
                )

            free_after = free_left(after, inputs, given_from_free=from_free, before=before) or 0
            next_delay = free_wake_delay(base_delay, after, free_fast(after, fast_until, free_after))
            next_inputs = self._next_inputs(inputs, next_carry_over)
            next_inputs[FREE_SEEN_KEY] = free_after
            if scheduled_job_id:
                next_inputs["modify_restore_finish_at_ts"] = int(after.get("finish_at_ts") or 0)
            if ga_id:
                self.save_game_client(ga_id, client)

            self.log(
                jid,
                "info",
                (
                    f"Ciclo concluido: cidade={city_name} | destino={target_label} | doado={donation_amount:,} "
                    f"| do_saldo_gratis={from_free:,} | saldo_gratis_restante={free_after:,} "
                    f"| falta_agora={after['remaining']:,} | carry_over={next_carry_over:,} | proximo_em={next_delay}s"
                ),
            )
            return RunnerResult(
                success=True,
                reschedule_seconds=next_delay,
                reschedule_inputs=next_inputs,
                data={
                    "city_id": city_id,
                    "city_name": city_name,
                    "island_id": before["island_id"],
                    "donation_type": donation_type,
                    "planned_amount": planned_amount,
                    "amount": donation_amount,
                    "remaining_before": before["remaining"],
                    "remaining_after": after["remaining"],
                    "carry_over": next_carry_over,
                    "finish_at_ts": after["finish_at_ts"],
                    "modify_job_id": scheduled_job_id,
                    "free_used": from_free,
                    "free_left": free_after,
                },
            )
        except Exception as exc:
            if self.is_network_error(exc):
                # A missing response after submission cannot prove the donation failed.
                # Wait for the next normal cycle instead of immediately spending again.
                delay = max(300, base_delay) if donation_attempted else 300
                result = self.network_error_result(jid, exc, reschedule_seconds=delay)
                result.reschedule_inputs = self._next_inputs(
                    inputs, next_carry_over if donation_attempted else carry_over_amount,
                )
                result.data.update(retry_delay=delay, donation_outcome_unknown=donation_attempted)
                if donation_attempted:
                    self.log(jid, "warn", "Doacao enviada sem confirmacao final. Sem repeticao imediata; verificar no proximo ciclo normal.")
                return result
            exc_str = str(exc)
            if donation_attempted and not job.get("_expansion_seen") and EXPANSION_STARTED in exc_str.casefold():
                # N-291: another account finished the level between the reading and the donation. Nothing was given;
                # read again and wait for the expansion by the same rule as when it was already going
                self.log(jid, "info", f"{target_label.capitalize()} de {city_name} entrou em expansão antes desta doação; nada foi doado")
                return self.execute({**job, "_expansion_seen": True})
            # Transient game states that should reschedule silently (not mark as error)
            _TRANSIENT_PATTERNS = (
                "ainda está em construção",
                EXPANSION_STARTED,
                "still under construction",
                "serraria",
                "sawmill",
            )
            is_transient = any(p in exc_str.lower() for p in _TRANSIENT_PATTERNS) or is_quantity_refused(exc_str)
            retry_delay = 3600 if is_transient else 60
            level = "info" if is_transient else "error"
            self.log(jid, level, f"Erro no ciclo: {exc_str} | retry_em={retry_delay}s")
            if not is_transient:
                logger.exception("DonateLoopRunner failed for job %s", jid)
            return RunnerResult(
                success=is_transient,  # transient = finished (not error), non-transient = error
                reschedule_seconds=retry_delay,
                reschedule_inputs=self._next_inputs(inputs, carry_over_amount),
                data={"error": exc_str, "retry_delay": retry_delay},
            )

    @staticmethod
    def _to_int(raw: Any, default: int) -> int:
        try:
            return int(str(raw).strip())
        except Exception:
            return default

    @staticmethod
    def _next_inputs(inputs: dict[str, Any], carry_over_amount: int) -> dict[str, Any]:
        next_inputs = dict(inputs)
        next_inputs["carry_over_amount"] = max(0, int(carry_over_amount))
        return next_inputs

    def _schedule_modify_restore(
        self,
        *,
        jid: str,
        current_inputs: dict[str, Any],
        finish_at_ts: int,
        city_id: str,
        city_name: str,
        client,
        baseline: dict[str, Any] | None = None,
    ) -> str:
        if finish_at_ts <= 0:
            return ""
        already_scheduled_for = self._to_int(current_inputs.get("modify_restore_finish_at_ts"), 0)
        if already_scheduled_for == finish_at_ts:
            return ""
        if baseline is None:
            baseline = fetch_worker_baseline(client, int(city_id))
        gold = fetch_global_gold(client)
        if gold < 0:
            self.log(jid, "warn", f"Ouro negativo ({gold:,}); ajuste de producao nao agendado")
            return ""
        modify_delay = max(60, int(finish_at_ts - time.time()) + RETRY_BUFFER_SECONDS)
        spawned = self.hub.spawn_job(
            jid,
            action_code=23,
            inputs=build_modify_production_inputs(
                city_id,
                city_name,
                baseline,
                restore_mode=str(current_inputs.get("post_production_mode") or "preserve"),
                custom_sawmill_percent=current_inputs.get("post_sawmill_percent"),
                custom_luxury_percent=current_inputs.get("post_luxury_percent"),
            ),
            delay_seconds=modify_delay,
        )
        new_job_id = str(spawned.get("new_job_id") or "")
        if new_job_id:
            self.log(
                jid,
                "info",
                f"Ajuste de producao agendado: job={new_job_id} em {modify_delay}s",
            )
        return new_job_id

    def _compute_donation_amount(
        self,
        *,
        city_context: dict[str, Any],
        before_state: dict[str, Any],
        method: int,
        method_value: int,
        interval_minutes: int,
    ) -> int:
        if method == 3:
            return max(0, method_value)

        if method == 1:
            city_resp = self._fetch_city_resources(before_state["city_id"])
            wood = city_resp["wood"]
            storage_capacity = city_resp["storage_capacity"]
            keep_percent = max(0, min(100, method_value))
            max_wood = int(storage_capacity * (keep_percent / 100.0))
            return max(0, wood - max_wood)

        city_resp = self._fetch_city_resources(before_state["city_id"])
        production_percent = max(0, min(100, method_value))
        wood_prod_h = int(city_resp.get("wood_production_h") or 0)
        return max(0, int((wood_prod_h * production_percent / 100.0) * (interval_minutes / 60.0)))

    @staticmethod
    def _target_level_reached(project_state: dict[str, Any], target_level: int) -> bool:
        if target_level <= 0:
            return False
        current_level = int(project_state.get("level") or 0)
        next_level = int(project_state.get("next_level") or 0)
        if current_level >= target_level:
            return True
        return bool(project_state.get("is_upgrading")) and next_level >= target_level

    def _reserved_for(self, jid: str, ga_id: str | None, city_id: str, resource_key: str) -> int:
        """What the construction plan keeps for this city and resource (0 when unknown)."""
        if not ga_id or not resource_key:
            return 0
        try:
            payload = self.hub.get_construction_reservations(game_account_id=ga_id, city_ids=[city_id]) or {}
            bucket = (payload.get("reservations") or {}).get(str(city_id)) or {}
            return max(0, self._to_int(bucket.get(resource_key, bucket.get("glas") if resource_key == "crystal" else 0), 0))
        except Exception as exc:  # noqa: BLE001 - without the reservations, donate only what the city has
            self.log(jid, "warn", f"Reservas de construcao indisponiveis: {exc}")
            return 0

    def _fetch_city_resources(self, city_id: str) -> dict[str, int]:
        client = getattr(self, "_current_client", None)
        if client is None:
            raise RuntimeError("client_not_bound")
        resp = client._request("GET", client._server_url, params={"view": "city", "cityId": int(city_id)})
        html = resp.text
        city = extract_city_data(html)
        resource_match = re.search(
            r'\\"resource\\":(\d+),\\"2\\":(\d+),\\"1\\":(\d+),\\"4\\":(\d+),\\"3\\":(\d+)}',
            html,
        )
        storage_match = re.search(r"maxResources:\s*JSON\.parse\('{\\\"resource\\\":(\d+),", html)
        production_match = re.search(r'resourceProduction:\s*([0-9.]+)', html)
        if not resource_match or not storage_match:
            raise ValueError(f"city_resources_not_found:{city_id}")
        return {
            "wood": clean_number(resource_match.group(1)),
            # the game numbers the tradegoods: 1 wine, 2 marble, 3 crystal, 4 sulfur (N-130)
            "marble": clean_number(resource_match.group(2)),
            "wine": clean_number(resource_match.group(3)),
            "sulfur": clean_number(resource_match.group(4)),
            "crystal": clean_number(resource_match.group(5)),
            "storage_capacity": clean_number(storage_match.group(1)),
            "wood_production_h": int(float(production_match.group(1)) * 3600) if production_match else 0,
            "island_id": clean_number(city.get("islandId")),
        }

    def get_or_login_game_client(self, job_id: str, account_id: str, game_account_id: str | None, creds: dict[str, Any], *, allow_cached: bool = True):
        client = super().get_or_login_game_client(job_id, account_id, game_account_id, creds, allow_cached=allow_cached)
        self._current_client = client
        return client
