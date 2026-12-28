"""
Runner de Espionagem Mundial — ação 16 (WorldSpyRunner).

Arquitetura event-driven com mailbox (100% sem race condition):

  1. Primeira execução: root_id = jid (o próprio job é a raiz).
     Cria fallback via reschedule_job com __campaign_root_id=root_id.
     Hub atualiza root.progress_json["current_runner_id"] = fallback.
     Spawna filhos com __root_job_id=root_id.

  2. Filho (ac=15) termina (done phase):
     Chama hub.notify_parent(root_job_id).
     Hub: SELECT FOR UPDATE no current_runner → append inbox → se dormindo
          longe, adianta scheduled_for para +5s e re-dispatcha via Celery.

  3. Fallback acorda (em 5s ou pelo timer de 4h):
     Lê progress_json["inbox"] — notificações acumuladas de todos os filhos.
     Processa, spawna para safehouses livres, cria novo fallback.
     Hub atualiza root.current_runner_id = novo_fallback.

  4. 0 alvos + 0 safehouses ativas → encerra sem reagendar.

Safehouses:
  city_ids — IDs de cidades com Casa de Espionagem, separados por vírgula.
  Suporte ao formato multi-GA: "{ga_pk}:{city_id}".

Filtros de alvo:
  only_inactive    — apenas inativos
  region_x_min/max — retângulo X no mapa
  region_y_min/max — retângulo Y no mapa
  max_total_score  — pontuação total — 0=sem limite
  max_army_score   — pontuação de exército — 0=sem limite

Inteligência:
  skip_if_valid    — pula cidades com intel válida para todas as missões
  intel_ttl_hours  — validade da intel (horas). 0 = usa AppSetting.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from sessions.game_session_service import LoginCooldownActive

logger = logging.getLogger(__name__)

ERROR_RESCHEDULE = 5  * 60        # 5 min em caso de erro
FALLBACK_DELAY   = 4  * 60 * 60  # 4h — fallback caso notificação falhe
REREAD_SHARE_PCT = 25   # N-173: share of the free safehouses a round may spend reading a city again
FALLBACK_RETRY_WAITS = (3, 10)    # espera (s) antes da 2ª e 3ª tentativa de criar o fallback

# Missões cujo resultado é global ao jogador (não varia por cidade).
# Basta espiionar UMA cidade por owner_id por ciclo completo.
PLAYER_SCOPE_MISSIONS: frozenset[int] = frozenset({
    3,   # Nível de pesquisa
    7,   # Tropas e frotas (movimentos — global ao player)
    10,  # Observar comunicação
    21,  # Ver estado
    24,  # Cargo na aliança
    25,  # Forma de governo
    26,  # Invenções
    27,  # Colônias
})


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_int(value, default=None):
    try:
        return int(value) if value is not None and str(value).strip() != "" else default
    except (TypeError, ValueError):
        return default


def _owner_scope_key(owner_id: str, owner_name: str) -> str:
    name = str(owner_name or "").strip().casefold()
    if name:
        return f"name:{name}"
    return str(owner_id or "").strip()


def _parse_mission_list(raw: Any) -> list[int]:
    values = raw if isinstance(raw, (list, tuple, set)) else str(raw or "").split(",")
    parsed: list[int] = []
    for value in values:
        try:
            mission_id = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if mission_id not in parsed:
            parsed.append(mission_id)
    return parsed


@register_runner(16)
class WorldSpyRunner(BaseRunner):
    """Orquestra espionagem event-driven em múltiplas cidades via ac=15.

    Mailbox pattern: root job é estável, filhos sempre notificam o mesmo ID.
    Hub mantém root.progress_json["current_runner_id"] apontando para o
    fallback ativo. Notificações são enfileiradas atomicamente — 100% correto
    mesmo com filhos terminando simultaneamente.
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid   = job["job_id"]
        ga_id = str(job.get("game_account_id") or "").strip()
        inputs: dict = job.get("inputs") or {}

        # ── Campaign root ID (mailbox pattern) ───────────────────────────────
        # Na primeira execução não existe __campaign_root_id → sou o root.
        # Nas execuções seguintes (fallbacks), o root é preservado nos inputs.
        root_id = str(inputs.get("__campaign_root_id") or "").strip() or jid

        # ── Inputs de alerta de raid ──────────────────────────────────────────
        raid_alert_enabled   = bool(inputs.get("raid_alert_enabled", False))
        raid_threshold       = _parse_int(inputs.get("raid_alert_threshold"), 50000)
        # N-163: the campaign runs in passes; a pass ends when every target was read in it, the next one starts
        # pass_interval_hours later (0 = the campaign ends with the pass)
        pass_started_at = str(inputs.get("__pass_started_at") or "").strip() or _utc_now_iso()
        pass_interval_hours = max(0, _parse_int(inputs.get("pass_interval_hours"), 72))
        raid_source_city     = str(inputs.get("raid_source_city_id") or "").strip()
        raid_transporters    = _parse_int(inputs.get("raid_transporters"), 0)
        raid_max_trips       = _parse_int(inputs.get("raid_max_trips"), 5)
        spied_player_ids: set[str] = set(inputs.get("__spied_player_ids") or [])
        # N-377: one character per player for the whole pass (all its cities); it also keeps characters that share
        # IP from dealing with the same player at the same time, which the game refuses
        owner_holders_raw = inputs.get("__owner_holders") or {}
        owner_holders: dict[str, str] = dict(owner_holders_raw) if isinstance(owner_holders_raw, dict) else {}
        claimed_targets_raw = inputs.get("__claimed_targets") or {}
        claimed_targets: dict[str, dict[str, Any]] = (
            dict(claimed_targets_raw) if isinstance(claimed_targets_raw, dict) else {}
        )

        # Failed sources are scoped to one target and one pass, never to the whole player.
        rejected = dict(inputs.get("__rejected_sources") or {})
        # ── Inbox: notificações de filhos acumuladas ──────────────────────────
        progress: dict = job.get("progress") or {}
        inbox: list = progress.get("inbox") or []
        if inbox:
            self.log(jid, "info",
                     f"[WorldSpy] Inbox: {len(inbox)} notificação(ões) de filhos recebida(s)")
            for entry in inbox:
                cid   = str(entry.get("child_job_id", "?"))[:8]
                csrc  = entry.get("source_city_id", "?")
                ctgt  = entry.get("target_city_id", "?")
                cok   = entry.get("success", "?")
                mdone = entry.get("missions_done", [])
                mfail = entry.get("missions_failed", [])
                if ctgt and ctgt in claimed_targets:
                    claimed_targets.pop(ctgt, None)
                if entry.get("blocked_source") and ctgt and csrc:
                    rejected[ctgt] = sorted(set(rejected.get(ctgt, [])) | {str(csrc)})
                    if set(entry.get("missions_failed") or []) & PLAYER_SCOPE_MISSIONS:
                        spied_player_ids.discard(_owner_scope_key(
                            str(entry.get("target_owner_id") or ""), str(entry.get("target_owner") or "")))
                if entry.get("interaction_blocked"):
                    blocked_owner = str(entry.get("owner_id") or "")
                    if blocked_owner and owner_holders.get(blocked_owner) == str(entry.get("game_account_id") or ""):
                        owner_holders.pop(blocked_owner, None)
                self.log(jid, "info",
                         f"[WorldSpy]   ↳ job={cid} src={csrc} tgt={ctgt} "
                         f"success={cok} done={mdone} fail={mfail}")

                # Raid alert é tratado pelo scan_raid_alerts no fim da execução
                # (varredura completa do server, idempotente, controla ignored via DB).

        # ── Inputs de configuração ────────────────────────────────────────────
        city_ids_raw = str(inputs.get("city_ids") or "").strip()

        # Parse safehouses — suporta legado "city_id" e multi-GA "{ga_pk}:{city_id}"
        city_entries: list[dict] = []
        for entry in city_ids_raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                ga_pk, city_game_id = entry.split(":", 1)
                city_entries.append({"ga_pk": ga_pk.strip(), "city_game_id": city_game_id.strip()})
            else:
                city_entries.append({"ga_pk": ga_id, "city_game_id": entry})

        if not city_entries:
            self.log(jid, "error", "city_ids não configurado.")
            return RunnerResult(success=False)

        missions_raw       = str(inputs.get("missions") or "3,5").strip()
        only_inactive      = bool(inputs.get("only_inactive", True))
        x_min              = _parse_int(inputs.get("region_x_min"))
        x_max              = _parse_int(inputs.get("region_x_max"))
        y_min              = _parse_int(inputs.get("region_y_min"))
        y_max              = _parse_int(inputs.get("region_y_max"))
        max_total_score    = _parse_int(inputs.get("max_total_score"), 0)
        max_army_score     = _parse_int(inputs.get("max_army_score"), 0)
        skip_if_valid      = bool(inputs.get("skip_if_valid", True))
        intel_ttl_hours    = max(0, _parse_int(inputs.get("intel_ttl_hours"), 0))
        max_detection_risk = float(inputs.get("max_detection_risk") or 35)
        recall_after       = bool(inputs.get("recall_after", True))
        save_reports       = bool(inputs.get("save_reports", True))
        delete_after_save  = bool(inputs.get("delete_after_save", False))

        # Parse missions e separar por escopo
        mission_ids: list[int] = []
        for m in missions_raw.split(","):
            try:
                mission_ids.append(int(m.strip()))
            except (ValueError, TypeError):
                pass
        if not mission_ids:
            mission_ids = [3, 5]

        city_missions:   list[int] = [m for m in mission_ids if m not in PLAYER_SCOPE_MISSIONS]
        player_missions: list[int] = [m for m in mission_ids if m in PLAYER_SCOPE_MISSIONS]
        has_player_scope = bool(player_missions)

        unique_gas  = len({e["ga_pk"] for e in city_entries})
        region_desc = (
            f"[{x_min}:{y_min}→{x_max}:{y_max}]"
            if any(v is not None for v in (x_min, x_max, y_min, y_max))
            else "mapa inteiro"
        )
        ttl_desc = f"{intel_ttl_hours}h" if intel_ttl_hours else "padrão"

        self.log(jid, "info",
                 f"[WorldSpy] safehouses={len(city_entries)} ({unique_gas} conta(s)) "
                 f"missions={mission_ids} inactive={only_inactive} region={region_desc} "
                 f"max_total={max_total_score or '—'} max_army={max_army_score or '—'} "
                 f"ttl={ttl_desc} root={root_id[:8]}")

        # ── Consulta hub ──────────────────────────────────────────────────────
        all_source_city_ids = [e["city_game_id"] for e in city_entries]
        deferred = {target for target, sources in rejected.items()
                    if set(all_source_city_ids).issubset(sources)}
        try:
            result = self.hub.get_spy_targets(
                deferred_targets=sorted(deferred),
                only_inactive=only_inactive,
                x_min=x_min,
                x_max=x_max,
                y_min=y_min,
                y_max=y_max,
                max_total_score=max_total_score or 0,
                max_army_score=max_army_score or 0,
                skip_if_valid=skip_if_valid,
                missions=mission_ids,
                limit=200,
                game_account_id=ga_id,
                intel_ttl_hours=intel_ttl_hours,
                source_cities=all_source_city_ids,
                pass_since=pass_started_at,
                covered_owners=sorted(spied_player_ids),
                prioritize=True,
                rich_threshold=raid_threshold,
            )
        except Exception as exc:
            self.log(jid, "error", f"Erro ao buscar alvos: {exc}")
            return RunnerResult(success=False, reschedule_seconds=ERROR_RESCHEDULE)

        targets: list[dict]    = result.get("targets") or []
        targets = [t for t in targets if str(t.get("game_city_id")) not in deferred]
        dump_id                = result.get("dump_id") or "?"
        busy_sources: set[str] = set(result.get("busy_source_cities") or [])
        source_coords: dict    = result.get("source_coords") or {}
        free_entries           = [e for e in city_entries if e["city_game_id"] not in busy_sources]

        # Ordenar alvos por distância mínima de qualquer safehouse livre.
        if targets and source_coords and free_entries:
            free_coords = [
                source_coords[e["city_game_id"]]
                for e in free_entries
                if e["city_game_id"] in source_coords
            ]
            if free_coords:
                def _min_dist_sq(t: dict) -> float:
                    tx, ty = t.get("x", 0), t.get("y", 0)
                    return min((tx - s["x"]) ** 2 + (ty - s["y"]) ** 2 for s in free_coords)
                # N-163: the hub's value tier first (rich, never read, poor), then the nearest free safehouse
                targets.sort(key=lambda t: (_parse_int(t.get("priority"), 1), _min_dist_sq(t)))

        self.log(jid, "info",
                 f"[WorldSpy] Dump {dump_id}: {len(targets)} alvos pendentes | "
                 f"safehouses ocupadas={len(busy_sources)}/{len(city_entries)} "
                 f"livres={len(free_entries)}")

        if claimed_targets and not busy_sources:
            claimed_targets.clear()
        # N-168: a reservation lasts while its spy job does; the old ones held targets (rich ones too) for ever
        if result.get("active_targets") is not None:
            active_targets = set(result["active_targets"])
            claimed_targets = {cid: info for cid, info in claimed_targets.items() if cid in active_targets}

        if claimed_targets:
            targets = [
                t for t in targets
                if str(t.get("game_city_id") or "").strip() not in claimed_targets
            ]

        # ── Ciclo completo? ───────────────────────────────────────────────────
        if not targets and not busy_sources:
            if not pass_interval_hours:
                self.log(jid, "info", "[WorldSpy] ✓ Ciclo completo. Sem alvos e sem filhos ativos. Encerrando.")
                return RunnerResult(success=True)
            self.log(jid, "info",
                     f"[WorldSpy] ✓ Volta concluída (desde {pass_started_at[:16].replace('T', ' ')} UTC): todos os alvos "
                     f"da região lidos nesta volta. Próxima volta em {pass_interval_hours} h.")
            return RunnerResult(
                success=True,
                reschedule_seconds=pass_interval_hours * 3600,
                reschedule_inputs={
                    "__campaign_root_id": root_id,
                    "__pass_started_at": "",
                    "__spied_player_ids": [],
                    "__claimed_targets": {},
                    "__owner_holders": {},
                    "__rejected_sources": {},
                },
            )

        # ── Criar fallback ANTES de spawnar ───────────────────────────────────
        # reschedule_job com __campaign_root_id faz hub atualizar
        # root.progress_json["current_runner_id"] = novo_fallback.
        # Filhos notificam o root (ID estável) → hub acorda o fallback correto.
        projected_spied_player_ids = set(spied_player_ids)
        projected_claimed_targets = dict(claimed_targets)
        if has_player_scope and free_entries and targets:
            projected_free_slots = len(free_entries)
            projected_dispatched: set[str] = set()
            for target in targets:
                if projected_free_slots <= 0:
                    break
                projected_city_id = str(target.get("game_city_id") or "").strip()
                if not projected_city_id or projected_city_id in projected_dispatched:
                    continue
                projected_missing = _parse_mission_list(target.get("missing_missions")) or mission_ids
                projected_owner_key = ""
                if any(m in PLAYER_SCOPE_MISSIONS for m in projected_missing):
                    projected_owner_key = _owner_scope_key(
                        str(target.get("owner_id") or "").strip(),
                        str(target.get("owner_name") or "").strip(),
                    )
                if projected_owner_key:
                    projected_spied_player_ids.add(projected_owner_key)
                projected_dispatched.add(projected_city_id)
                projected_claimed_targets[projected_city_id] = {
                    "target_city_name": str(target.get("city_name") or ""),
                    "target_owner": str(target.get("owner_name") or ""),
                }
                projected_free_slots -= 1
        elif free_entries and targets:
            projected_free_slots = len(free_entries)
            projected_dispatched: set[str] = set()
            for target in targets:
                if projected_free_slots <= 0:
                    break
                projected_city_id = str(target.get("game_city_id") or "").strip()
                if not projected_city_id or projected_city_id in projected_dispatched:
                    continue
                projected_dispatched.add(projected_city_id)
                projected_claimed_targets[projected_city_id] = {
                    "target_city_name": str(target.get("city_name") or ""),
                    "target_owner": str(target.get("owner_name") or ""),
                }
                projected_free_slots -= 1

        # Sem fallback a campanha morre (os filhos notificariam um job encerrado): tenta de novo e,
        # se o hub continuar recusando, encerra esta rodada pedindo outra em 5 min, sem espalhar filhos.
        next_jid = ""
        last_exc: Exception | None = None
        for attempt, wait in enumerate((0, *FALLBACK_RETRY_WAITS), start=1):
            if wait:
                time.sleep(wait)
            try:
                resp_next = self.hub.reschedule_job(
                    jid,
                    delay_seconds=FALLBACK_DELAY,
                    inputs={
                        "__campaign_root_id": root_id,
                        "__pass_started_at": pass_started_at,
                        "__spied_player_ids": sorted(projected_spied_player_ids),
                        "__claimed_targets": projected_claimed_targets,
                        "__owner_holders": owner_holders,
                        "__rejected_sources": rejected,
                    },
                )
                next_jid = resp_next.get("new_job_id", "")
                break
            except Exception as exc:
                last_exc = exc
                self.log(jid, "warn", f"[WorldSpy] Falha ao criar fallback (tentativa {attempt}): {exc}")
        if not next_jid:
            self.log(jid, "error",
                     f"[WorldSpy] Fallback não criado ({last_exc}). Nenhum filho enviado; "
                     f"nova rodada em {ERROR_RESCHEDULE // 60} min.")
            return RunnerResult(
                success=False,
                reschedule_seconds=ERROR_RESCHEDULE,
                reschedule_inputs={
                    "__campaign_root_id": root_id,
                    "__pass_started_at": pass_started_at,
                    "__spied_player_ids": sorted(spied_player_ids),
                    "__claimed_targets": claimed_targets,
                    "__owner_holders": owner_holders,
                    "__rejected_sources": rejected,
                },
            )
        self.log(jid, "info",
                 f"[WorldSpy] Fallback criado: {str(next_jid)[:8]} "
                 f"(root={root_id[:8]} → pointer atualizado)")

        # ── Apenas aguardando filhos (sem novos alvos) ────────────────────────
        if not targets:
            self.log(jid, "info",
                     f"[WorldSpy] {len(busy_sources)} safehouse(s) ativas, sem novos alvos. "
                     f"Aguardando notificações via mailbox.")
            return RunnerResult(success=True)

        # ── Tem alvos mas todas as safehouses ocupadas ────────────────────────
        if not free_entries:
            self.log(jid, "info",
                     f"[WorldSpy] {len(targets)} alvo(s) pendente(s) mas todas as "
                     f"{len(city_entries)} safehouses ocupadas. Aguardando via mailbox.")
            return RunnerResult(success=True)

        # ── N-377: which free character may deal with which player now (one question per character) ────────
        allowed: dict[str, dict[str, bool]] = {}
        waiting_logged: set[str] = set()
        target_owner_ids = sorted({str(t.get("owner_id") or "").strip() for t in targets if t.get("owner_id")})[:500]
        if target_owner_ids:
            for free_ga in sorted({e["ga_pk"] for e in free_entries}):
                verdicts = self.hub.interaction_check(free_ga, player_ids=target_owner_ids)
                allowed[free_ga] = {pid: bool(v.get("ok", True)) for pid, v in (verdicts or {}).items()}

        # ── Spawna jobs filhos (ac=15) para safehouses livres ─────────────────
        spawned           = 0
        skipped           = 0
        remaining_free    = list(free_entries)
        dispatched_cities: set[str] = set()  # guard contra duplicatas no dump
        # N-173: at most this share of the free safehouses reads again a city read before; the rest moves the ring on
        reread_share = max(0, min(100, _parse_int(inputs.get("reread_share_pct"), REREAD_SHARE_PCT)))
        rereads_left = max(1, (len(free_entries) * reread_share + 99) // 100) if reread_share else 0
        has_new = any(t.get("last_stock") is None for t in targets)

        for target in targets:
            if not remaining_free:
                self.log(jid, "info",
                         f"[WorldSpy] Safehouses livres esgotadas após {spawned} spawns. "
                         f"{len(targets) - spawned - skipped} alvos restantes para próxima rodada.")
                break

            target_city_id = str(target.get("game_city_id") or "").strip()
            if not target_city_id or target_city_id in dispatched_cities:
                skipped += 1
                continue
            reread = target.get("last_stock") is not None
            if reread and has_new and rereads_left <= 0:
                skipped += 1
                continue

            # Determinar missões para esta cidade
            owner_id = str(target.get("owner_id") or "").strip()
            owner_name = str(target.get("owner_name") or "").strip()

            # N-377: who takes this player -- whoever already has it, otherwise a free character the rule allows
            holder_key = owner_id or owner_name.casefold()
            holder = owner_holders.get(holder_key) if holder_key else None
            failed = set(rejected.get(target_city_id, []))
            # Wait for a busy house of the same character before considering a different character.
            exhausted = holder and failed and not any(
                e["ga_pk"] == holder and e["city_game_id"] not in failed for e in city_entries)
            if exhausted and not any(t.get("target_owner") == owner_name for t in claimed_targets.values()):
                holder = None
            choices = [e for e in remaining_free if e["city_game_id"] not in failed
                       and (not holder or e["ga_pk"] == holder)
                       and allowed.get(e["ga_pk"], {}).get(owner_id, not exhausted)]
            if not choices:
                skipped += 1
                if holder_key and holder_key not in waiting_logged:
                    waiting_logged.add(holder_key)
                    self.log(jid, "info",
                             f"[WorldSpy] {owner_name or owner_id}: "
                             + ("aguardando esconderijo livre da conta que está com este jogador."
                                if holder else "nenhuma conta livre pode interagir com este jogador agora."))
                continue
            player_scope_key = _owner_scope_key(owner_id, owner_name)
            player_already_covered = player_scope_key in spied_player_ids
            target_missing = _parse_mission_list(target.get("missing_missions")) or mission_ids
            target_city_missions = [m for m in target_missing if m not in PLAYER_SCOPE_MISSIONS]
            target_player_missions = [m for m in target_missing if m in PLAYER_SCOPE_MISSIONS]

            if target_player_missions and not player_already_covered:
                # Primeira cidade deste player: apenas as missões realmente faltantes.
                effective_missions = target_missing
                if player_scope_key:
                    spied_player_ids.add(player_scope_key)
            elif target_city_missions:
                # Demais cidades do mesmo player: só missões por-cidade ainda faltantes.
                effective_missions = target_city_missions
            else:
                # Nada faltando nesta cidade, ou só faltam missões player-scope já cobertas.
                skipped += 1
                self.log(jid, "info",
                         f"[WorldSpy] Pulando {target.get('city_name')} — sem missões pendentes "
                         f"para este alvo (missing={target_missing}, owner_covered={player_already_covered}).")
                continue

            effective_missions_raw = ",".join(str(m) for m in effective_missions)

            source_entry = choices[spawned % len(choices)]
            source_city  = source_entry["city_game_id"]
            source_ga_pk = source_entry["ga_pk"]
            remaining_free = [e for e in remaining_free if e["city_game_id"] != source_city]

            child_inputs = {
                "city_id":             source_city,
                "target_city_id":      target_city_id,
                "target_city_name":    str(target.get("city_name") or ""),
                "target_owner":        str(target.get("owner_name") or ""),
                "target_owner_id":     str(target.get("owner_id") or ""),
                "island_id":           str(target.get("island_id") or ""),
                "mission_id":          effective_missions_raw,
                "max_detection_risk":  max_detection_risk,
                "recall_after":        recall_after,
                "save_reports":        save_reports,
                "delete_after_save":   delete_after_save,
                "__root_job_id":       root_id,  # mailbox: filho notifica sempre o root estável
            }

            try:
                resp = self.hub.spawn_job(
                    jid,
                    action_code=15,
                    inputs=child_inputs,
                    delay_seconds=spawned * 30,   # escalonar 30s
                    game_account_id=source_ga_pk,
                )
                spawned += 1
                dispatched_cities.add(target_city_id)
                if holder_key:
                    owner_holders[holder_key] = source_ga_pk
                if reread:
                    rereads_left -= 1
                claimed_targets[target_city_id] = {
                    "target_city_name": str(target.get("city_name") or ""),
                    "target_owner": str(target.get("owner_name") or ""),
                    "source_city_id": source_city,
                    "child_job_id": str(resp.get("new_job_id") or ""),
                }
                child_jid = resp.get("new_job_id", "?")
                scope_tag = "city+player" if any(m in PLAYER_SCOPE_MISSIONS for m in effective_missions) else "city"
                self.log(jid, "info",
                         f"[WorldSpy] → {target.get('city_name')} ({target.get('owner_name')}) "
                         f"missions={effective_missions} [{scope_tag}] "
                         f"safehouse={source_city} ga={source_ga_pk[:8]}… job={str(child_jid)[:8]}")
            except Exception as exc:
                skipped += 1
                remaining_free.append(source_entry)
                claimed_targets.pop(target_city_id, None)
                self.log(jid, "warn",
                         f"[WorldSpy] Falha ao criar job para {target.get('city_name')}: {exc}")

        self.log(jid, "info",
                 f"[WorldSpy] {spawned} job(s) criado(s)"
                 + (f", {skipped} ignorado(s)" if skipped else "")
                 + f". Aguardando notificações via mailbox (root={root_id[:8]}).")

        # ── Varredura completa de raid alerts ─────────────────────────────────
        # Não depende do inbox — pega todos reports válidos do server e dispara
        # alertas para cidades acima do threshold que ainda não foram alertadas
        # (ou que têm report novo desde último alerta).
        if next_jid:
            try:
                self.hub.reschedule_job(
                    next_jid,
                    delay_seconds=FALLBACK_DELAY,
                    inputs={
                        "__campaign_root_id": root_id,
                        "__pass_started_at": pass_started_at,
                        "__spied_player_ids": sorted(spied_player_ids),
                        "__claimed_targets": claimed_targets,
                        "__owner_holders": owner_holders,
                        "__rejected_sources": rejected,
                    },
                )
            except Exception as exc:
                self.log(jid, "warn",
                         f"[WorldSpy] Falha ao sincronizar claims do fallback {str(next_jid)[:8]}: {exc}")

        if raid_alert_enabled:
            try:
                result = self.hub.scan_raid_alerts(
                    game_account_id=ga_id,
                    threshold=raid_threshold,
                    raid_source_city=raid_source_city,
                    raid_transporters=raid_transporters,
                    raid_max_trips=raid_max_trips,
                )
                if result:
                    self.log(jid, "info",
                             f"[WorldSpy] Raid alerts: checked={result.get('checked',0)} "
                             f"alerted={result.get('alerted',0)} skipped={result.get('skipped',0)}")
                    # Se hub indicar contas com snapshots velhos, spawna ac=2 + ac=13
                    refresh = result.get("refresh_needed") or []
                    spawned_refresh = 0
                    seen_gas: set[str] = set()
                    for r in refresh:
                        for stale_ga in (r.get("stale_game_account_ids") or []):
                            if stale_ga in seen_gas:
                                continue
                            seen_gas.add(stale_ga)
                            try:
                                self.ensure_status_refresh(
                                    jid,
                                    game_account_id=stale_ga,
                                    spawn_game_account_id=stale_ga,
                                    message=f"[WorldSpy] Check status solicitado para ga={stale_ga[:8]}",
                                )
                                self.hub.spawn_job(jid, action_code=13,  inputs={}, game_account_id=stale_ga)
                                spawned_refresh += 1
                            except LoginCooldownActive:
                                self.log(jid, "warn", f"[WorldSpy] Refresh pulado para ga={stale_ga[:8]}: login em cooldown")
                            except Exception as _exc:
                                self.log(jid, "warn", f"[WorldSpy] Falha refresh ga={stale_ga[:8]}: {_exc}")
                    if spawned_refresh:
                        self.log(jid, "info",
                                 f"[WorldSpy] {spawned_refresh} conta(s) refrescando (ac=100+ac=13). "
                                 f"Alerta Telegram virá no próximo ciclo.")
            except Exception as exc:
                self.log(jid, "warn", f"[WorldSpy] Falha no scan de raid alerts: {exc}")

        return RunnerResult(success=True)

    # ── Raid Alert ────────────────────────────────────────────────────────────

    def _check_raid_alert(
        self,
        *,
        jid: str,
        ga_id: str,
        target_city_id: str,
        island_id: str,
        target_name: str,
        target_owner: str,
        threshold: int,
        raid_source_city: str,
        raid_transporters: int,
        raid_max_trips: int,
    ) -> None:
        """Verifica intel do alvo e envia alerta Telegram se recursos > threshold."""
        from services.combat import (
            format_battle_summary,
            recommend_army,
            transporters_needed,
            trips_needed,
            loot_capacity,
        )

        # Buscar relatório mais recente do alvo no hub
        try:
            intel = self.hub.get_latest_spy_intel(
                target_city_id=target_city_id,
                game_account_id=ga_id,
            )
        except Exception as exc:
            self.log(jid, "warn",
                     f"[WorldSpy] Falha ao buscar intel de {target_city_id}: {exc}")
            return

        if not intel:
            self.log(jid, "info",
                     f"[WorldSpy] {target_name}/{target_city_id}: sem intel disponível no hub.")
            return

        # Extrair recursos e tropas
        resources: dict[str, int] = intel.get("resources") or {}
        troops:    dict[int, int]  = {int(k): int(v)
                                       for k, v in (intel.get("troops") or {}).items()
                                       if int(v) > 0}
        wall_level = int(intel.get("wall_level") or 1)
        total_res  = sum(resources.values())

        if total_res < threshold:
            self.log(jid, "info",
                     f"[WorldSpy] {target_name}: recursos={total_res:,} < threshold={threshold:,} — sem alerta.")
            return

        # Calcular força recomendada
        rec = recommend_army(troops, wall_level=wall_level)
        n_transporters = raid_transporters or transporters_needed(total_res)
        n_trips        = trips_needed(total_res, n_transporters) if n_transporters else "?"

        # Buscar tempo de viagem real via fetch_plunder_view
        travel_seconds = 0
        if raid_source_city and island_id:
            try:
                from sessions.game_session_service import GameSessionService
                client = GameSessionService(hub=self.hub).get_or_create_client(ga_id, jid=jid)
                view = client.fetch_plunder_view(
                    int(raid_source_city), int(target_city_id), int(island_id)
                )
                travel_seconds = view.get("travel_seconds", 0)
                if travel_seconds:
                    self.log(jid, "info",
                             f"[WorldSpy] ETA para raid em {target_name}: "
                             f"{travel_seconds//3600}h {(travel_seconds%3600)//60}min")
            except Exception as exc:
                logger.warning("[WorldSpy] Falha ao buscar ETA de viagem: %s", exc)

        summary = format_battle_summary(
            enemy_units=troops,
            recommendation=rec,
            resources=resources,
            n_transporters=n_transporters,
            travel_seconds=travel_seconds,
            wall_level=wall_level,
        )

        city_label = target_name or target_city_id
        owner_label = target_owner or "?"
        title  = f"🏴‍☠️ Alvo rico: {city_label} ({owner_label})"
        body   = (
            f"{summary}\n\n"
            f"Para roubar: dispare ac=1007 com\n"
            f"  source_city_id={raid_source_city or '(configurar)'}\n"
            f"  target_city_id={target_city_id}\n"
            f"  island_id={island_id}\n"
            f"  transporters={n_transporters}\n"
            f"  max_trips={raid_max_trips}"
        )

        self.log(jid, "info",
                 f"[WorldSpy] 🏴‍ Alerta de raid: {city_label} ({owner_label}) "
                 f"recursos={total_res:,} > threshold={threshold:,}")

        # Botões inline: Roubar agora / Ignorar
        # callback_data limitado a 64 bytes — usar IDs curtos
        can_win_icon = "✅" if rec["can_win_with_recommended"] else "⚠️"
        raid_cb = f"raid_now:{target_city_id}:{island_id}:{ga_id}"
        skip_cb = f"raid_skip:{target_city_id}"
        reply_markup = {
            "inline_keyboard": [[
                {"text": f"{can_win_icon} Roubar agora", "callback_data": raid_cb},
                {"text": "❌ Ignorar",                   "callback_data": skip_cb},
            ]]
        }

        try:
            self.hub.send_notification(
                event="raid_alert",
                game_account_id=ga_id,
                title=title,
                body=body,
                metadata={
                    "target_city_id":   target_city_id,
                    "island_id":        island_id,
                    "target_name":      target_name,
                    "target_owner":     target_owner,
                    "total_resources":  total_res,
                    "resources":        resources,
                    "troops":           {str(k): v for k, v in troops.items()},
                    "wall_level":       wall_level,
                    "recommended_army": {str(k): v for k, v in rec["recommended"].items()},
                    "raid_source_city": raid_source_city,
                    "raid_transporters": n_transporters,
                    "raid_max_trips":   raid_max_trips,
                    "can_win":          rec["can_win_with_recommended"],
                    "reply_markup":     reply_markup,
                },
            )
        except Exception as exc:
            logger.warning("[WorldSpy] Falha ao enviar notificação de raid: %s", exc)
