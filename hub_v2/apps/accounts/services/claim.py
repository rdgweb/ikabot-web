"""N-409: a lobby registered twice (N-407) goes to who confirms it by the lobby's own e-mail.

Only for a repeated lobby. The e-mail is the one the agents read in the lobby, never the one typed, and the reading of
the registration that has the lobby must say the same: an agent run by the person asking cannot choose where it goes.
"""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.auth.tokens import hash_agent_token

from ..models import Account, AccountClaim, GameAccount
from .discover_service import held_by

logger = logging.getLogger(__name__)

VALID_FOR = timedelta(hours=24)
WAIT = timedelta(minutes=5)
PER_DAY = 3


def masked(email: str) -> str:
    name, _, domain = str(email).partition("@")
    return f"{name[:2]}•••@{domain}" if domain else ""


def owner_email(account, holder) -> str:
    """Where the confirmation goes; "" when the lobby's e-mail is not certain (then it is the support's)."""
    if holder is None or not holder.lobby_email_validated or not account.lobby_email_validated:
        return ""
    same = (account.lobby_email.lower() == holder.lobby_email.lower() and account.lobby_user_id
            and account.lobby_user_id == holder.lobby_user_id)
    return holder.lobby_email if same and getattr(settings, "EMAIL_READY", False) else ""


def state(account) -> dict:
    """What the held account's card offers: {"email": masked or "", "sent_at": the e-mail still waiting}."""
    email = owner_email(account, held_by(account))
    waiting = AccountClaim._base_manager.filter(account=account, used_at__isnull=True, expires_at__gt=timezone.now()).first()
    return {"email": masked(email), "sent_at": waiting.created_at if email and waiting else None}


def send(account, user, base_url: str) -> tuple[bool, str]:
    from apps.notifications.mail import send_mail

    holder = held_by(account)
    email = owner_email(account, holder)
    if not email:
        return False, "Não foi possível confirmar por e-mail. Fale com o suporte."
    now = timezone.now()
    recent = AccountClaim._base_manager.filter(account=account, created_at__gt=now - timedelta(days=1))
    if recent.filter(created_at__gt=now - WAIT).exists():
        return False, "O e-mail acabou de ser enviado. Aguarde alguns minutos para pedir outro."
    if recent.count() >= PER_DAY:
        return False, "Limite de envios de hoje atingido. Tente amanhã ou fale com o suporte."
    token = secrets.token_urlsafe(32)
    claim = AccountClaim._base_manager.create(account=account, holder=holder, token_hash=hash_agent_token(token),
                                        requested_by=user if getattr(user, "pk", None) else None, expires_at=now + VALID_FOR)
    try:
        send_mail("Confirme a sua conta no IkaHub",
                  "Sua conta do GameForge foi cadastrada de novo no IkaHub, e ela já estava em uso em outro cadastro.\n\n"
                  f"• Conta: {masked(email)}\n• Pedido em: {timezone.localtime(now):%d/%m/%Y às %H:%M}\n• Vale até: {timezone.localtime(now + VALID_FOR):%d/%m/%Y às %H:%M}\n\n"
                  "Foi você? Confirme: a conta passa a funcionar no cadastro novo e fica pausada no anterior.\n\n"
                  f"Confirmar minha conta:\n{base_url}/confirmar-conta/{token}/\n\n"
                  "Não foi você? Não confirme e troque a senha do GameForge: alguém entrou na sua conta.",
                  None, [email], label="Sua conta do jogo", title="Esta conta é sua?", site=base_url)
    except Exception:  # noqa: BLE001
        claim.delete()
        logger.warning("Claim e-mail of account %s failed", account.pk, exc_info=True)
        return False, "O e-mail não pôde ser enviado agora. Tente de novo mais tarde."
    AccountClaim._base_manager.filter(account=account, used_at__isnull=True).exclude(pk=claim.pk).update(expires_at=now)
    return True, f"E-mail enviado para {masked(email)}."


def find(token: str):
    """The claim behind a link while it can still be used: the lobby must still be with the same registration."""
    if not token or len(token) > 100:
        return None
    claim = (AccountClaim._base_manager.filter(token_hash=hash_agent_token(token), used_at__isnull=True, expires_at__gt=timezone.now())
             .select_related("account__organization", "holder__organization").first())
    if claim is None or not claim.account.active:
        return None
    holder = held_by(claim.account)
    return claim if holder is not None and holder.pk == claim.holder_id else None


def confirm(token: str) -> bool:
    """The lobby changes registration: paused where it was, on where it was asked (within the plan)."""
    from apps.audit.services import record
    from apps.billing.quotas import plan_lock
    from apps.billing.services import room_for
    from apps.notifications.services import deliver, members

    with transaction.atomic():
        claim = find(token)
        if claim is None:
            return False
        pair = sorted((claim.account_id, claim.holder_id), key=str)
        list(Account._base_manager.select_for_update().filter(pk__in=pair).order_by("pk"))
        if not AccountClaim._base_manager.filter(pk=claim.pk, used_at__isnull=True).update(used_at=timezone.now()):
            return False
        account, holder = claim.account, claim.holder
        plan_lock(account.organization)
        now = timezone.now()
        GameAccount._base_manager.filter(account=holder).update(active=False, in_use_elsewhere=True, updated_at=now)
        for ga in GameAccount._base_manager.filter(account=account).order_by("created_at"):
            ga.in_use_elsewhere = False
            ga.active = not ga.blocked and room_for(account.organization, 1)
            ga.save(update_fields=["active", "in_use_elsewhere", "updated_at"])
    from .first_read import ask

    ask(GameAccount._base_manager.filter(account=account).select_related("account__node").order_by("created_at"))      # N-425
    mine, theirs = account.organization, holder.organization
    key = f"account_claim:{claim.pk}"
    if theirs is not None:
        deliver(members(theirs), kind="account_moved", title=f"{holder.label}: conta pausada", organization=theirs, source_key=f"{key}:out",
                body="O dono confirmou, pelo e-mail do GameForge, o uso desta conta em outro cadastro.", url="/organizacao/subcontas/")
    if mine is not None:
        deliver(members(mine), kind="account_moved", title=f"{account.label}: conta confirmada", organization=mine, source_key=f"{key}:in",
                body="A conta foi liberada neste cadastro.", url="/organizacao/subcontas/", tone="good")
    deliver(members(None), kind="duplicate_account", title=f"Conta mudou de cadastro: {account.label}", source_key=f"{key}:admin",
            body=f"Confirmada por e-mail. Saiu de {theirs or 'sem organização'}, agora em {mine or 'sem organização'}",
            url=f"/sistema/organizacoes/{mine.pk}/" if mine else "")
    record("account.claimed", target=account, target_label=account.label, actor_kind="system", organization=mine)
    return True
