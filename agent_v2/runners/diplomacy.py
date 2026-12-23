"""
Diplomacy runners.

Action codes:
    30  DiplomacyCheckRunner  — verifica inbox e notifica via Telegram (recorrente)
    31  DiplomacySendRunner   — envia mensagem/resposta/tratado (pontual, criado pelo webhook)
"""

from __future__ import annotations

import logging
from typing import Any

from core.runner_registry import register_runner
from game_client.exceptions import ActionError
from runners.base import BaseRunner, RunnerResult

logger = logging.getLogger(__name__)

# IDs de mensagens já vistos são guardados no checkpoint state com esta chave
_SEEN_KEY = "diplomacy_seen_ids"
# TTL máximo de IDs vistos (evitar crescimento infinito)
_SEEN_MAX = 500


def save_ip_sharing(hub, ga_id, client, result, outcomes=None):
    from datetime import datetime, timezone
    from ipaddress import ip_address
    from urllib.parse import urlparse
    from hashlib import sha256
    from core.heartbeat import _fetch_external_ip

    observed_at = datetime.now(timezone.utc).isoformat()
    proxy_url = str(getattr(client.session, "_proxy_url", "") or "")
    parsed = urlparse(proxy_url if "://" in proxy_url else "http://" + proxy_url) if proxy_url else None
    fingerprint = sha256(f"{(parsed.hostname or '').lower()}:{parsed.port or 0}".encode()).hexdigest() if parsed else ""
    try:
        exit_ip = str(ip_address(_fetch_external_ip(proxy_url)))
    except (ValueError, TypeError):
        exit_ip = None  # A failed network measurement must not discard the real agreement list.
    payload = {"game_account_id": str(ga_id), "peers": result["peers"], "proxy_fingerprint": fingerprint,
               "exit_ip": exit_ip, "observed_at": observed_at}
    if outcomes:
        payload["outcomes"] = outcomes   # N-334: the result of each pair outlives the job
    return hub._post("/api/agent/diplomacy/ip-sharing/", payload)


@register_runner(32)
class IPSharingRunner(BaseRunner):
    def execute(self, job):
        from game_client.actions.ip_sharing import IPSharingAction

        jid, aid, ga_id = job["job_id"], job["account_id"], job.get("game_account_id")
        inputs = job.get("inputs") or {}
        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})
        if inputs.get("mode") == "close":
            return self._close(jid, inputs)
        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = None
        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)
            result = IPSharingAction(client).execute(inputs.get("mode", "read"), inputs.get("target_name", ""), inputs.get("target_player_id", ""))
            save_ip_sharing(self.hub, ga_id, client, result)
            self.log(jid, "info", f"Partilha verificada no jogo: {len(result['peers'])} parceiro(s).")
            return RunnerResult(success=True, data=result)
        except Exception as exc:
            self.log(jid, "error", f"Partilha: {exc}. Verifique o estado antes de repetir um envio.")
            return RunnerResult(success=False, data={"error": str(exc)})
        finally:
            if client is not None:
                self.save_game_client(ga_id, client)

    def _close(self, jid, inputs):
        """N-334: close every missing pair of the job in one pass, one account session at a time.

        Each pair is read again on its own side first: the job never trusts the hub's picture.
        missing -> A invites, B accepts; A invited already -> B accepts; B invited -> A accepts.
        """
        import time
        from game_client.actions.ip_sharing import IPSharingAction

        accounts = {str(a["id"]): a for a in inputs.get("accounts") or [] if a.get("id")}
        pairs = [(str(a), str(b)) for a, b in inputs.get("pairs") or [] if str(a) in accounts and str(b) in accounts]
        clients, outcomes = {}, {}

        def session(ga_id):
            if ga_id not in clients:
                account_id = accounts[ga_id]["account_id"]
                creds = self.resolve_credentials(account_id, {}, game_account_id=ga_id)
                if not creds:
                    raise ActionError("credenciais da conta indisponíveis")
                clients[ga_id] = self.get_or_login_game_client(jid, account_id, ga_id, creds)
            return clients[ga_id]

        def state(ga_id, other):
            name = accounts[other]["name"].casefold()
            peers = IPSharingAction(session(ga_id)).read()["peers"]
            return next((p["state"] for p in peers if p["name"].casefold() == name), "missing")

        def accept(ga_id, other):
            # The invitation can take a moment to show on the other side.
            for attempt in range(3):
                if state(ga_id, other) == "incoming":
                    return IPSharingAction(session(ga_id)).execute("accept", accounts[other]["name"])
                time.sleep(3)
            raise ActionError("o pedido não apareceu do outro lado")

        try:
            for a, b in pairs:
                names = f"{accounts[a]['name']} e {accounts[b]['name']}"
                try:
                    current = state(a, b)
                    if current == "incoming":
                        accept(a, b)
                    elif current != "active":
                        if current == "missing":
                            IPSharingAction(session(a)).execute("invite", accounts[b]["name"])
                        accept(b, a)
                    if state(a, b) != "active":
                        raise ActionError("o jogo não mostra o acordo ativo")
                    outcomes[(a, b)] = {"ok": True, "message": ""}
                    self.log(jid, "info", f"Partilha: {names} -- acordo ativo.")
                except Exception as exc:  # noqa: BLE001 - one pair never stops the others
                    outcomes[(a, b)] = {"ok": False, "message": str(exc)[:240]}
                    self.log(jid, "warn", f"Partilha: {names} -- não fechou: {exc}")
            # Final reading of every account touched, so the page shows the game as it is now.
            for ga_id in accounts:
                if ga_id not in clients:
                    continue
                mine = [{"peer_game_account_id": b, **result} for (a, b), result in outcomes.items() if a == ga_id]
                try:
                    save_ip_sharing(self.hub, ga_id, clients[ga_id], IPSharingAction(clients[ga_id]).read(), mine)
                except Exception as exc:  # noqa: BLE001
                    self.log(jid, "warn", f"Partilha: leitura final de {accounts[ga_id]['name']} falhou: {exc}")
        finally:
            for ga_id, client in clients.items():
                self.save_game_client(ga_id, client)
        done = sum(1 for r in outcomes.values() if r["ok"])
        self.log(jid, "info", f"Partilha: {done} de {len(pairs)} acordo(s) fechado(s).")
        return RunnerResult(success=done == len(pairs), data={"closed": done, "total": len(pairs)})


def _build_telegram_text(msg: dict, db_uuid: str) -> str:
    """Formata uma mensagem do inbox para enviar via Telegram (HTML).

    O UUID do DiplomacyMessage é incluído no comando /replyto para que
    o webhook consiga identificar a mensagem e determinar a ação correta.
    """
    sender = msg.get("sender") or "Desconhecido"
    subject = msg.get("subject") or "(sem assunto)"
    body = msg.get("body") or ""
    date = msg.get("date") or ""
    actions: list[dict] = msg.get("actions") or []

    # Determinar tipo de mensagem pelo set de ações disponíveis
    action_types = {a["msg_type"] for a in actions}
    has_treaty = 79 in action_types

    if has_treaty:
        header = "🤝 <b>Pedido de Tratado Cultural</b>"
    elif actions:
        header = "📋 <b>Mensagem requer ação</b>"
    else:
        header = "📨 <b>Nova mensagem de diplomacia</b>"

    lines = [header, f"<b>De:</b> {sender}", f"<b>Assunto:</b> {subject}"]
    if date:
        lines.append(f"<b>Data:</b> {date}")
    if body:
        lines.append(f"\n{body}")

    # Instrução de resposta — formato unificado via UUID
    lines.append("")
    if actions:
        lines.append(f"✅ Aceitar: <code>/replyto {db_uuid} yes</code>")
        lines.append(f"❌ Recusar: <code>/replyto {db_uuid} no</code>")
        lines.append(f"<i>(Opcional: adicione texto após yes/no)</i>")
    else:
        lines.append(f"↩️ Responder: <code>/replyto {db_uuid} &lt;texto&gt;</code>")

    return "\n".join(lines)


def _diplomacy_notification_metadata(msg: dict, db_uuid: str) -> dict:
    actions: list[dict] = msg.get("actions") or []
    action_types = {a["msg_type"] for a in actions}
    if 79 in action_types:
        message_kind = "treaty"
    elif actions:
        message_kind = "action"
    else:
        message_kind = "message"
    return {
        "db_uuid": db_uuid,
        "sender": msg.get("sender") or "Desconhecido",
        "subject": msg.get("subject") or "(sem assunto)",
        "message_body": msg.get("body") or "",
        "game_date": msg.get("date") or "",
        "has_actions": bool(actions),
        "message_kind": message_kind,
    }


@register_runner(30)
class DiplomacyCheckRunner(BaseRunner):
    """Verifica o inbox de diplomacia e envia notificações via Telegram.

    Inputs esperados (definidos no catálogo):
        city_id          — ID de qualquer cidade do jogador (necessário para GET)
        interval_minutes — Intervalo de recheck em minutos (padrão 60)
        notify_telegram  — Enviar notificações pelo Telegram (padrão True)
        once             — uma leitura só, sem reagendar (N-412)
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        city_id = inputs.get("city_id")
        if not city_id:
            return RunnerResult(success=False, data={"error": "city_id é obrigatório"})

        interval_minutes = max(5, int(inputs.get("interval_minutes") or 60))
        # N-412: "Atualizar agora" asks for one reading only
        again = 0 if inputs.get("once") else interval_minutes * 60
        notify_telegram = bool(inputs.get("notify_telegram", True))

        # Carregar IDs já vistos do estado salvo
        recovery = inputs.get("__recovery") if isinstance(inputs.get("__recovery"), dict) else {}
        seen_ids: set[str] = set(recovery.get(_SEEN_KEY) or [])

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)
            self.log(jid, "info", f"Verificando inbox de diplomacia (city_id={city_id})")

            result = client.get_diplomacy_inbox(city_id)
            messages = result.get("messages", [])
            friends = result.get("friends")
            self.log(jid, "info", f"Inbox: {len(messages)} mensagens encontradas"
                                  + (f"; {len(friends)} amigo(s)" if friends is not None else "; amigos não lidos"))

            # Salvar todas as mensagens no hub (upsert) e obter UUIDs para referência no Telegram
            msg_uuid_map: dict[str, str] = {}  # game_msg_id → db_uuid
            if messages or friends is not None:
                hub_messages = [
                    {
                        "game_msg_id": m["id"],
                        "sender": m.get("sender") or "",
                        "subject": m.get("subject") or "",
                        "body": m.get("body") or "",
                        "game_date": m.get("date") or "",
                        "receiver_id": m.get("receiver_id") or "",
                        "reply_to": m.get("reply_to") or "",
                        "actions": m.get("actions") or [],
                    }
                    for m in messages
                ]
                try:
                    save_result = self.hub.save_diplomacy_messages(ga_id, hub_messages, friends=friends)
                    msg_uuid_map = save_result.get("message_ids") or {}
                    self.log(jid, "info",
                             f"Mensagens salvas no hub: {save_result.get('saved', 0)} "
                             f"({save_result.get('new_count', 0)} novas)")
                except Exception as exc:
                    self.log(jid, "warning", f"Falha ao salvar mensagens no hub: {exc}")

            # Notificar apenas mensagens novas não lidas
            new_unread = [m for m in messages if m.get("unread") and m["id"] not in seen_ids]

            if not new_unread:
                self.log(jid, "info", "Nenhuma mensagem nova não lida")
            else:
                self.log(jid, "info", f"{len(new_unread)} mensagem(ns) nova(s) não lida(s)")

            for msg in new_unread:
                seen_ids.add(msg["id"])
                if notify_telegram:
                    db_uuid = msg_uuid_map.get(msg["id"], "")
                    self._notify_message(jid, aid, ga_id, msg, job, db_uuid)

            # Também marcar mensagens lidas como vistas para não notificar depois
            for msg in messages:
                seen_ids.add(msg["id"])

            # Manter tamanho do conjunto controlado
            if len(seen_ids) > _SEEN_MAX:
                seen_ids = set(list(seen_ids)[-_SEEN_MAX:])

            self.save_game_client(ga_id, client)

            return RunnerResult(
                success=True,
                reschedule_seconds=again,
                reschedule_inputs={
                    **inputs,
                    "__recovery": {_SEEN_KEY: list(seen_ids)},
                },
                data={
                    "total_messages": len(messages),
                    "new_unread": len(new_unread),
                },
            )

        except Exception as exc:
            self.log(jid, "error", f"Erro ao verificar diplomacia: {exc}")
            return RunnerResult(
                success=False,
                reschedule_seconds=again,
                reschedule_inputs={
                    **inputs,
                    "__recovery": {_SEEN_KEY: list(seen_ids)},
                },
                data={"error": str(exc)},
            )

    def _notify_message(
        self,
        job_id: str,
        account_id: str,
        game_account_id: str,
        msg: dict,
        job: dict,
        db_uuid: str = "",
    ) -> None:
        """Envia notificação Telegram para uma mensagem nova."""
        try:
            agent_name = str(job.get("agent") or "")
            metadata = _diplomacy_notification_metadata(msg, db_uuid)
            self.hub.send_notification(
                event="diplomacy_message",
                game_account_id=game_account_id,
                account_id=account_id,
                title="Nova mensagem de diplomacia",
                body=msg.get("body") or "",
                agent_name=agent_name,
                metadata=metadata,
            )
        except Exception:
            logger.exception("Falha ao enviar notificação de diplomacia")


@register_runner(31)
class DiplomacySendRunner(BaseRunner):
    """Envia uma mensagem, resposta ou resposta de tratado na diplomacia.

    Criado pelo webhook do Telegram quando o usuário clica em botão inline
    ou envia o comando /replyto.

    Inputs esperados (definidos no catálogo):
        city_id      — ID de qualquer cidade do jogador (para obter actionRequest)
        receiver_id  — ID do jogador destinatário
        msg_type     — 50=mensagem, 79=aceitar tratado, 80=recusar tratado (ou outro)
        content      — Texto da mensagem (obrigatório para msg_type=50)
        reply_to     — ID da mensagem original (opcional, para respostas)
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        if not ga_id:
            self.log(jid, "error", "game_account_id é obrigatório")
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        receiver_id = inputs.get("receiver_id")
        msg_type = str(inputs.get("msg_type") or "50").strip()
        content = inputs.get("content") or ""
        reply_to = inputs.get("reply_to")

        if not receiver_id:
            self.log(jid, "error", "receiver_id é obrigatório")
            return RunnerResult(success=False, data={"error": "receiver_id é obrigatório"})
        if msg_type == "50" and not content:
            self.log(jid, "error", "content é obrigatório para msg_type=50")
            return RunnerResult(success=False, data={"error": "content é obrigatório para msg_type=50"})

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais não encontradas para esta conta")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)

            if msg_type == "79":
                self.log(jid, "info", f"Aceitando tratado cultural de player_id={receiver_id}")
                client.accept_treaty(receiver_id)
                action_label = "Tratado aceito"
            elif msg_type == "80":
                self.log(jid, "info", f"Recusando tratado cultural de player_id={receiver_id}")
                client.decline_treaty(receiver_id)
                action_label = "Tratado recusado"
            else:
                self.log(jid, "info", f"Enviando msg para player_id={receiver_id} msg_type={msg_type}")
                client.send_diplomacy_message(
                    receiver_id=receiver_id,
                    msg_type=msg_type,
                    content=content,
                    reply_to=reply_to,
                )
                action_label = f"Enviado (tipo {msg_type})"

            self.save_game_client(ga_id, client)
            self.log(jid, "info", action_label)

            return RunnerResult(success=True, data={"action": action_label})

        except Exception as exc:
            self.log(jid, "error", f"Erro ao enviar diplomacia: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})
