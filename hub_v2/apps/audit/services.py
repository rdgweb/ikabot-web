"""Recording audit events (N-120).

Inside a request the events are kept and written when the response leaves without a server error,
the same action on many rows merged into one event with the count. Outside a request (commands,
the agent's own work) only explicit calls record, and they write at once.
A failure here never breaks what the person was doing.
"""
from __future__ import annotations

import contextvars
import ipaddress
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

RETENTION_DAYS = getattr(settings, "AUDIT_RETENTION_DAYS", 365)

# action -> (category, what the screen says)
ACTIONS = {
    "privacy.export_requested": ("acesso", "Solicitou exportação de dados"),
    "privacy.export_ready": ("acesso", "Gerou arquivo de dados"),
    "privacy.requested": ("acesso", "Agendou exclusão da conta"),
    "privacy.canceled": ("acesso", "Cancelou exclusão da conta"),
    "privacy.blocked": ("acesso", "Exclusão impedida por responsabilidade administrativa"),
    "privacy.erased": ("acesso", "Conta excluída após o prazo"),
    "user.otp_enabled": ("acesso", "Ativou o segundo fator"),
    "user.otp_disabled": ("acesso", "Desativou o segundo fator"),
    "service.policy": ("config", "Alterou limites do serviço"),
    "service.mail_test": ("config", "Testou o envio de e-mail"),
    "support.created": ("suporte", "Abriu chamado de suporte"),
    "support.replied": ("suporte", "Respondeu chamado de suporte"),
    "support.changed": ("suporte", "Atualizou chamado de suporte"),
    "retention.batch": ("config", "Processou lote de retenção"),
    "retention.completed": ("config", "Concluiu retenção do banco"),
    "login": ("acesso", "Entrou"),
    "logout": ("acesso", "Saiu"),
    "login_failed": ("acesso", "Tentativa de login falhou"),
    "account.created": ("contas", "Cadastrou conta do GameForge"),
    "account.updated": ("contas", "Alterou conta do GameForge"),
    "account.deleted": ("contas", "Apagou conta do GameForge"),
    "gameaccount.updated": ("contas", "Alterou subconta"),
    "gameaccount.deleted": ("contas", "Apagou subconta"),
    "node.created": ("nos", "Cadastrou nó"),
    "node.updated": ("nos", "Alterou nó"),
    "node.deleted": ("nos", "Apagou nó"),
    "dockerhost.platform_changed": ("nos", "Alterou as vagas de agente da máquina"),
    "billing.value_fixed": ("config", "Corrigiu o valor da assinatura no Asaas"),
    "espionage.sharing": ("config", "Mudou a espionagem compartilhada"),
    "billing.trial_lobbies": ("config", "Alterou o limite de contas do teste"),
    "organization.lobby_limit": ("config", "Alterou o limite de contas da organização"),
    "node.platform_created": ("nos", "Reservou o agente da plataforma"),
    "node.platform_released": ("nos", "Cancelou a reserva do agente da plataforma"),
    "dockerhost.created": ("nos", "Cadastrou máquina"),
    "dockerhost.updated": ("nos", "Alterou máquina"),
    "dockerhost.deleted": ("nos", "Apagou máquina"),
    "proxyprofile.created": ("proxies", "Cadastrou proxy"),
    "proxyprofile.updated": ("proxies", "Alterou proxy"),
    "proxyprofile.deleted": ("proxies", "Apagou proxy"),
    "preset.created": ("jobs", "Criou preset"),
    "preset.updated": ("jobs", "Alterou preset"),
    "preset.deleted": ("jobs", "Apagou preset"),
    "job.created": ("jobs", "Criou job"),
    "job.cancelled": ("jobs", "Cancelou job"),
    "workflow.created": ("jobs", "Criou workflow"),
    "workflow.deleted": ("jobs", "Apagou workflow"),
    "control.opened": ("controle", "Assumiu o controle manual"),
    "control.ended": ("controle", "Controle manual encerrado"),
    "control.cinema.opened": ("controle", "Abriu o Cineteatro no controle manual"),
    "control.cinema.video_completed": ("controle", "Concluiu um vídeo do Cineteatro"),
    "control.cinema.reward_requested": ("controle", "Solicitou uma recompensa do Cineteatro"),
    "setting.changed": ("config", "Alterou configuração"),
    "telegram.changed": ("config", "Alterou o Telegram"),
    "captcha.changed": ("config", "Alterou o captcha"),
    "user.created": ("usuarios", "Criou usuário"),
    "user.updated": ("usuarios", "Alterou usuário"),
    "user.password": ("usuarios", "Trocou senha"),
    "user.preferences": ("usuarios", "Alterou preferências pessoais"),
    "user.sessions_revoked": ("acesso", "Encerrou sessões do Hub"),
    "user.email_requested": ("usuarios", "Solicitou confirmação de e-mail"),
    "user.email_delivery_failed": ("usuarios", "Falhou envio de confirmação de e-mail"),
    "user.email_cancelled": ("usuarios", "Cancelou solicitação de e-mail"),
    "user.email_verified": ("usuarios", "Verificou e-mail"),
    "user.email_changed": ("usuarios", "Confirmou troca de e-mail"),
    "user.deleted": ("usuarios", "Apagou usuário"),
    "membership.changed": ("usuarios", "Mudou papel"),
    "account.claim_sent": ("contas", "Pediu confirmação da conta por e-mail"),
    "account.claimed": ("contas", "Conta confirmada por e-mail"),
    "credentials.delivered": ("credenciais", "Senhas entregues ao agente"),
    "invite.created": ("usuarios", "Criou convite"),
    "terms.accepted": ("usuarios", "Aceitou os termos"),
    "invite.accepted": ("usuarios", "Aceitou convite e os termos"),
    "invite.requested": ("usuarios", "Pediu convite pelo site"),
    "signup.created": ("usuarios", "Criou conta pelo site"),
    "signup.confirmed": ("usuarios", "Confirmou o e-mail e abriu a organização"),
    "user.password_reset": ("usuarios", "Redefiniu a senha pelo e-mail"),
    "organization.renamed": ("usuarios", "Renomeou a organização"),
    "member.invited": ("usuarios", "Convidou para a organização"),
    "member.removed": ("usuarios", "Tirou da organização"),
    "billing.checkout": ("plano", "Abriu o pagamento do plano"),
    "billing.changed": ("plano", "Trocou a faixa do plano"),
    "billing.canceled": ("plano", "Cancelou a assinatura"),
    "piracy.month_planned": ("jobs", "Montou o plano da pirataria do mês"),
    "piracy.month_closed": ("jobs", "Encerrou o plano da pirataria do mês"),
    "piracy.target_added": ("jobs", "Adicionou um alvo de pirataria"),
    "piracy.month_paused": ("jobs", "Pausou o plano da pirataria"),
    "piracy.month_resumed": ("jobs", "Retomou o plano da pirataria"),
    "piracy.target_removed": ("jobs", "Retirou um alvo de pirataria"),
    "preset.common": ("jobs", "Tornou um preset comum a todas as organizações"),
    "preset.common_removed": ("jobs", "Tirou um preset dos comuns"),
    "billing.subscriptions_opened": ("plano", "Abriu as assinaturas para os clientes"),
    "billing.subscriptions_closed": ("plano", "Fechou as assinaturas dos clientes"),
    "organization.trial_extended": ("plano", "Estendeu o teste de uma organização"),
    "organization.exempt": ("plano", "Isentou uma organização"),
    "organization.exempt_removed": ("plano", "Retirou a isenção de uma organização"),
    "organization.courtesy": ("plano", "Mudou a cortesia de uma organização"),
    "organization.paused": ("usuarios", "Pausou uma organização"),
    "organization.sharing_off": ("usuarios", "Tirou uma organização do compartilhamento de espionagem"),
    "organization.sharing_on": ("usuarios", "Devolveu uma organização ao compartilhamento de espionagem"),
    "organization.resumed": ("usuarios", "Reativou uma organização"),
    "organization.deleted": ("usuarios", "Apagou uma organização"),
    "organization.proxies_on": ("plano", "Ligou os proxies da plataforma de uma conta"),
    "organization.proxies_off": ("plano", "Desligou os proxies da plataforma de uma conta"),
    "organization.agent_on": ("plano", "Ligou o agente da plataforma de uma conta"),
    "organization.agent_off": ("plano", "Desligou o agente da plataforma de uma conta"),
}
CATEGORIES = {
    "suporte": "Suporte",
    "acesso": "Acesso", "contas": "Contas", "nos": "Nós e máquinas", "proxies": "Proxies", "jobs": "Jobs",
    "controle": "Controle manual", "config": "Configurações", "usuarios": "Usuários", "credenciais": "Credenciais", "plano": "Plano",
}


@dataclass
class _Context:
    request: object
    events: list = field(default_factory=list)


_current: contextvars.ContextVar[_Context | None] = contextvars.ContextVar("audit_context", default=None)


def begin(request):
    return _current.set(_Context(request=request))


def finish(token, *, write: bool) -> None:
    context = _current.get()
    _current.reset(token)
    if write and context and context.events:
        _write(_merge(context.events))


def rehome_organization(organization, to) -> int:
    """N-203: an organization the system's administrator deletes keeps its history: its events (written and still
    waiting for the response) move to `to` — nothing is changed or removed but the organization they point at."""
    from django.db import models as django_models

    from .models import AuditEvent

    context = _current.get()
    for event in (context.events if context else []):
        if getattr(event.get("organization"), "pk", None) == organization.pk:
            event["organization"] = to
    return django_models.QuerySet.update(AuditEvent.objects.filter(organization=organization), organization=to)


def current_request():
    context = _current.get()
    return context.request if context else None


def acting_user():
    """The person behind the current web request (never the agent API)."""
    request = current_request()
    if request is None or request.path.startswith("/api/"):
        return None
    user = getattr(request, "user", None)
    return user if getattr(user, "is_authenticated", False) else None


def client_ip(request) -> str | None:
    raw = (request.META.get("HTTP_X_REAL_IP") or request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0]
           or request.META.get("REMOTE_ADDR") or "").strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def organization_of(target, user=None):
    """Whose event it is: the target's organization, its account's, the person's, or the default one."""
    for path in ("organization", "account.organization", "node.organization", "game_account.account.organization"):
        value = target
        for part in path.split("."):
            value = getattr(value, part, None) if value is not None else None
        if value is not None and hasattr(value, "slug"):
            return value
    if user is not None and getattr(user, "pk", None):
        membership = user.memberships.select_related("organization").first() if hasattr(user, "memberships") else None
        if membership:
            return membership.organization
    from apps.orgs.services import default_organization

    return default_organization()


def record(action: str, *, target=None, target_label: str = "", user=None, actor_kind: str | None = None,
           actor_label: str = "", result: str = "ok", details: dict | None = None, organization=None) -> None:
    """Record one event. Inside a request it waits for the response; outside it writes now."""
    try:
        request = current_request()
        if user is None and actor_kind is None:
            user = acting_user()
        kind = actor_kind or ("user" if user is not None else "system")
        event = {
            "action": action,
            "category": ACTIONS.get(action, ("outros", action))[0],
            "user": user if kind == "user" else None,
            "actor_kind": kind,
            "actor_label": actor_label or (getattr(user, "get_username", lambda: "")() if user is not None else ""),
            "target_type": type(target).__name__.lower() if target is not None else "",
            "target_id": str(getattr(target, "pk", "") or "") if target is not None else "",
            "target_label": (target_label or (str(target) if target is not None else ""))[:200],
            "organization": organization or organization_of(target, user),
            "ip": client_ip(request) if request is not None else None,
            "user_agent": (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:200],
            "result": result,
            "details": details or {},
        }
        context = _current.get()
        if context is not None:
            context.events.append(event)
        else:
            _write([dict(event, count=1)])
    except Exception:  # noqa: BLE001 - the audit never breaks the action
        logger.exception("Audit event %s could not be recorded", action)


def _merge(events: list[dict]) -> list[dict]:
    merged: dict[tuple, dict] = {}
    for event in events:
        key = (event["action"], event["actor_kind"], getattr(event["user"], "pk", None), event["result"])
        if key not in merged:
            merged[key] = dict(event, count=1, _ids={event["target_id"]})
            continue
        first = merged[key]
        if event["target_id"] in first["_ids"]:
            continue                               # the same row saved twice in one request
        first["_ids"].add(event["target_id"])
        first["count"] += 1
        first["target_label"] = f"{first['target_label'].split(' e mais ')[0]} e mais {first['count'] - 1}"
    for event in merged.values():
        event.pop("_ids")
    return list(merged.values())


def _write(events: list[dict]) -> None:
    from .models import AuditEvent

    try:
        AuditEvent.objects.bulk_create([
            AuditEvent(
                organization=event["organization"], actor=event["user"], actor_label=event["actor_label"][:150],
                actor_kind=event["actor_kind"], action=event["action"], category=event["category"],
                target_type=event["target_type"][:64], target_id=event["target_id"][:64], target_label=event["target_label"],
                count=event["count"], ip=event["ip"], user_agent=event["user_agent"], result=event["result"],
                details=event["details"],
            )
            for event in events
        ])
        purge_if_due()
    except Exception:  # noqa: BLE001
        logger.exception("Audit events could not be written")


def purge_if_due() -> int:
    """Once a day (any process), drop what is older than the retention."""
    if not cache.add(f"audit:purge:{timezone.localdate():%Y%m%d}", 1, timeout=26 * 3600):
        return 0
    from .models import AuditEvent

    removed = AuditEvent.objects.purge_before(timezone.now() - timedelta(days=RETENTION_DAYS))
    if removed:
        logger.info("Audit retention: %s events older than %s days removed", removed, RETENTION_DAYS)
    return removed


def once_per(key: str, seconds: int) -> bool:
    """True the first time in the window (credentials delivered to an agent: once an hour per node)."""
    try:
        return bool(cache.add(f"audit:once:{key}", 1, timeout=seconds))
    except Exception:  # noqa: BLE001 - without cache, record every time
        return True
