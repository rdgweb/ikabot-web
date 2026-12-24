"""Transactional outbox. Payment confirmation and settlement may describe the same charge."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from apps.orgs.models import Membership
from apps.users.models import ServiceMail, TrialIdentity
from apps.users.protection import fingerprint, public_ip
from .models import BillingAccount


def claim(kind, value, organization_id):
    if not value:
        return True
    identity, _ = TrialIdentity.objects.get_or_create(
        fingerprint=fingerprint("trial:" + kind, value), defaults={"organization_key": str(organization_id)})
    return identity.organization_key == str(organization_id)


# An address seen with another organization's owner this recently still counts as that person.
IP_MEMORY = timedelta(days=90)


def claim_ip(ip, organization_id):
    """True when this public address is free or already this organization's; False when another trial used it."""
    if not public_ip(ip):
        return True
    key = fingerprint("trial:ip", ip)
    now = timezone.now()
    identity, created = TrialIdentity.objects.get_or_create(fingerprint=key, defaults={"organization_key": str(organization_id)})
    if created or identity.organization_key == str(organization_id):
        if not created and identity.created_at < now - timedelta(days=1):
            TrialIdentity.objects.filter(pk=key).update(created_at=now)      # still in use: keep it fresh
        return True
    if identity.created_at < now - IP_MEMORY:
        TrialIdentity.objects.filter(pk=key).update(organization_key=str(organization_id), created_at=now)
        return True
    return False


def remember_owner_ip(user, ip):
    """Each address an owner reaches the hub from belongs to their organizations' trial."""
    if not public_ip(ip):
        return
    for org_id in (Membership._base_manager.filter(user=user, role=Membership.OWNER)
                   .exclude(organization__slug="principal").values_list("organization_id", flat=True)):
        claim_ip(ip, org_id)


def owner_logged_in(sender, request, user, **kwargs):
    try:
        from apps.audit.services import client_ip

        remember_owner_ip(user, client_ip(request) if request is not None else None)
    except Exception:  # noqa: BLE001 - the login goes on either way
        import logging

        logging.getLogger(__name__).warning("Could not remember the owner's address", exc_info=True)


def check_trial(organization, email, ip=None):
    same_ip = not claim_ip(ip, organization.pk)
    if not claim("email", email, organization.pk) or same_ip:
        # A returning user may create a login again without restarting the trial.
        from .services import account_for
        plan = account_for(organization)
        BillingAccount.objects.filter(pk=plan.pk, status="trial").update(trial_ends_at=timezone.now())


def queue(org_id, reference, subject, body):
    owners = Membership._base_manager.filter(organization_id=org_id, role=Membership.OWNER,
                                             user__is_active=True).exclude(user__email="")
    for owner in owners:
        ServiceMail.objects.get_or_create(
            dedup_key=fingerprint("outbox", f"{org_id}:{owner.user_id}:{reference}"),
            defaults=dict(organization_id=org_id, user_id=owner.user_id, subject=subject,
                          body=body, due_at=timezone.now()))


def payment(account, event, obj):
    customer = obj.get("customer")
    if customer and not claim("asaas", customer, account.organization_id):
        if account.status == BillingAccount.TRIAL and account.trial_ends_at and account.trial_ends_at > timezone.now():
            account.trial_ends_at = timezone.now()
            account.save(update_fields=["trial_ends_at"])
    ref = obj.get("id")
    if not ref or obj.get("object") == "subscription":
        return
    if event in ("PAYMENT_RECEIVED", "PAYMENT_CONFIRMED"):
        try:
            amount = "R$ " + format(Decimal(str(obj["value"])), ".2f").replace(".", ",")
        except (InvalidOperation, KeyError, ValueError):
            amount = "valor disponível no painel"
        queue(account.organization_id, "receipt:" + ref, "Recibo de pagamento",
              f"Pagamento confirmado: {amount}. Veja o recibo em {settings.SITE_URL}/organizacao/plano/recibo/{ref}/")
    elif event in ("PAYMENT_OVERDUE", "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED", "PAYMENT_REPROVED_BY_RISK_ANALYSIS"):
        queue(account.organization_id, "failure:" + ref, "Pagamento vencido" if event == "PAYMENT_OVERDUE" else "Falha no pagamento",
              f"A cobrança {ref} exige atenção. Consulte o pagamento em Minha organização › Plano.")


def _how_to_go_on() -> str:
    """N-425: the plan's page only when customers can open it."""
    from .services import billing_open

    if billing_open():
        return f"escolha o seu plano: {settings.SITE_URL}/organizacao/plano/"
    return f"fale com a gente pelo suporte: {settings.SITE_URL}/suporte/"


def trial_ended():
    """N-425: one message when the trial is over (not to who never had one: the same person signing up again)."""
    now = timezone.now()
    for account in BillingAccount.objects.filter(status=BillingAccount.TRIAL, trial_ends_at__lte=now, trial_ends_at__gt=now - timedelta(days=2),
                                                 organization__active=True):
        if account.trial_ends_at - account.created_at < timedelta(days=1):
            continue
        queue(account.organization_id, "trial-ended:" + account.trial_ends_at.isoformat(), "Seu teste terminou",
              "Seu teste grátis terminou e as automações pararam.\n\n"
              "Suas contas, jobs e leituras continuam guardados, e nada foi cobrado.\n\n"
              f"Para voltar a usar, {_how_to_go_on()}")


def trial_notices():
    from apps.settings_app.operations import policy
    trial_ended()
    now = timezone.now()
    end = now + timedelta(days=policy()["trial_days"])
    for account in BillingAccount.objects.filter(status="trial", trial_ends_at__gt=now, trial_ends_at__lte=end):
        date = timezone.localtime(account.trial_ends_at, timezone.get_default_timezone())
        queue(account.organization_id, "trial:" + date.isoformat(), f"Seu teste termina em {date:%d/%m}",
              f"Seu teste grátis termina em {date:%d/%m/%Y às %H:%M}. Depois disso as automações param; "
              "nada é apagado e nada é cobrado.\n\n"
              f"Para continuar, {_how_to_go_on()}")


def deliver():
    if not settings.EMAIL_READY:
        return
    for _ in range(20):
        with transaction.atomic():
            now = timezone.now()
            item = ServiceMail.objects.select_for_update().filter(due_at__lte=now).order_by("due_at").first()
            if not item:
                return
            item.attempts += 1
            item.due_at = now + timedelta(minutes=5)
            item.save(update_fields=["attempts", "due_at"])
        owner = Membership._base_manager.filter(user_id=item.user_id, organization_id=item.organization_id,
                                                role=Membership.OWNER, user__is_active=True).select_related("user").first()
        if not owner or not owner.user.email:
            item.delete()
            continue
        try:
            sent = send_mail("IkaHub · " + item.subject, item.organization.name + "\n\n" + item.body,
                             None, [owner.user.email])
        except Exception:
            sent = False
        retry = None if sent or item.attempts >= 5 else now + timedelta(minutes=5 * item.attempts)
        ServiceMail.objects.filter(pk=item.pk).update(due_at=retry, sent_at=now if sent else None)

