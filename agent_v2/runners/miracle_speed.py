"""Poseidon and Hermes right before ships leave (N-141, N-386, N-434).

The bonus only counts for what leaves while it is on, so the hub is asked at each departure (it sees everything the
character is about to send). When it says so, the miracle is activated and confirmed here first, and only then do the
ships leave. Each departure is told back to the hub.
"""
from __future__ import annotations

import logging
import re
import time

logger = logging.getLogger(__name__)


def ask_hub(runner, jid, kind, seconds, **data):
    """The hub's answer for this departure, or None when it has none to give (older hub, no connection)."""
    if not seconds or seconds <= 0:
        return None
    try:
        answer = runner.hub.sea_decision(jid, {"kind": kind, "seconds": int(seconds), **data})
    except Exception as exc:
        logger.info("sea decision unavailable: %s", type(exc).__name__)
        return None
    return answer if isinstance(answer, dict) and isinstance(answer.get("activate"), list) else None


def tell_hub(runner, jid, kind, note=None, **data):
    note = note or {}
    try:
        runner.hub.sea_departure(jid, {
            "kind": kind, "activated": bool(note.get("activated")), "state": note.get("state") or "",
            "left": note.get("left") or 0, "reason": note.get("reason") or "", **data})
    except Exception as exc:
        logger.info("sea departure not recorded: %s", type(exc).__name__)


def names_to_activate(answer) -> list[str]:
    return [str(row.get("name")) for row in answer["activate"] if isinstance(row, dict)]


def note_of(answer) -> dict:
    return {key: answer.get(key) for key in ("state", "left", "reason")} if answer else {}


def before_shipment(runner, client, job, snapshot, *, ships, freighters, seconds, free):
    """(note for the record, True when the game was touched and the transport form must be opened again)."""
    jid, ga_id = job["job_id"], str(job.get("game_account_id") or "")
    answer = ask_hub(runner, jid, "ship", seconds, ships=ships, freighters=freighters, free=None if freighters else free)
    if answer is None or not ga_id:
        return {}, False
    note, touched, done = note_of(answer), False, []
    names = names_to_activate(answer)
    if names:
        found = snapshot()
        for name in names:
            touched |= before_sea_raid(runner, client, found, jid, str(job.get("account_id") or ""), ga_id, name,
                                       label="", status="activated_shipment", done=done)
    elif answer.get("state") == "kept":
        runner.log(jid, "info", f"Poseidon {answer.get('reason')}.")
    return settle(note, names, done), touched


def settle(note, names, done) -> dict:
    """What really happened to Poseidon at the temple."""
    if POSEIDON in names:
        note["activated"] = POSEIDON in done
        note["state"] = "activated" if note["activated"] else "failed"
    return note


# The executor serializes work by character. Briefly coalesce a batch, including
# a lost activation response. The game is authoritative after this short window.
_raid_attempts: dict[tuple[str, str], float] = {}


POSEIDON, HERMES = "Templo de Poseidon", "Templo de Hermes"


def regeneration_left(state):
    """Only the live countdown, never the static regeneration duration."""
    text = str(state.get("cooldown_text") or "").lower()
    _, marker, remaining = text.partition("tempo restante")
    if not marker or "ativado por" in str(state.get("duration_text") or "").lower():
        return 0
    units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([dhms])\b", remaining))


def before_attack(runner, client, snapshot, jid, aid, ga_id, names, *, fleet=False, on_regen=None, done=None):
    touched = False
    for name in (POSEIDON, HERMES):
        if name in names:
            touched |= before_sea_raid(runner, client, snapshot, jid, aid, ga_id, name, fleet,
                                       on_regen=on_regen, done=done)
    return touched


def before_sea_raid(runner, client, snapshot, jid, aid, ga_id, name=POSEIDON, fleet=False,
                    *, on_regen=None, return_eta=None, label="[Raid] ", status="", done=None):
    """Return whether we touched the game and must reopen the form. The names activated go to `done`."""
    from .economy import ActivateMiracleRunner

    def log(message):
        runner.log(jid, "info", f"{label}{name}: {message}")

    if not ga_id or time.monotonic() < _raid_attempts.get((ga_id, name), 0):
        log("pedido recente, sem repetir nesta viagem.")
        return False
    for city in (snapshot or {}).get("cities") or []:
        known = city.get("miracle_state") or {}
        if str(known.get("wonder_name", "")).split(" (")[0].strip() != name:
            continue
        temple = next((b for b in city.get("buildings", []) if b.get("building") == "temple"), {})
        pos = temple.get("position") or known.get("temple_position")
        cid = str(city.get("id") or "")
        if not cid.isdigit() or not str(pos).isdigit():
            continue
        try:
            state = client.get_temple_miracle_state(int(cid), int(pos))
            if (str(state.get("wonder_name", "")).split(" (")[0].strip() != name
                    or str(state.get("city_id") or cid) != cid):
                log("templo não confirmado, seguindo sem ativar.")
                return True
            if str(state.get("activate_state")).lower() != "enabled":
                if name == POSEIDON and on_regen and (left := regeneration_left(state)):
                    on_regen(int(time.time()) + left)
                log("indisponível, já ativo ou em regeneração.")
                return True
            if return_eta and (time.time() >= return_eta - 5 or
                               "ativado por" in str(state.get("duration_text") or "").lower()):
                log("janela encerrada ou bônus ativo, sem nova ativação.")
                return True
            _raid_attempts[ga_id, name] = time.monotonic() + 90
            after = client.activate_miracle(int(cid), int(pos))
            if not after or str(after.get("activate_state")).lower() == "enabled":
                log("ativação não confirmada pelo jogo.")
                return True
            ActivateMiracleRunner(runner.hub, runner.sessions)._persist_miracle_state(
                job_id=jid, account_id=aid, game_account_id=ga_id, snapshot=snapshot,
                city_id=cid, state=after, last_status=status or ("activated_return" if return_eta else
                "activated_fleet" if fleet else "activated_raid"))
            if done is not None:
                done.append(name)
            log("ativado para a volta do saque." if return_eta else
                "ativado antes da saída dos barcos." if status else "ativado antes do ataque.")
        except Exception as exc:
            log(f"não foi possível confirmar a ativação ({type(exc).__name__}). Seguindo com a missão.")
        return True
    log("nenhum templo correspondente identificado na última leitura.")
    return False
