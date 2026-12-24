"""N-260: what whoever runs the platform is told about: customers, agents, payments and machines. Each kind has its own
switch (bell and e-mail) in the preferences of the platform's administrators; nobody else ever sees them."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

logger = logging.getLogger(__name__)

LOW_DISK = 0.12                          # of the machine's disk still free
AWAY = timedelta(minutes=15)
BILLING, MACHINES = "/sistema/organizacoes/?aba=cobranca", "/sistema/organizacoes/?aba=maquinas"


def tell(kind: str, title: str, body: str = "", *, url: str = "", key: str = "", group: str = "", tone: str | None = None) -> None:
    from . import services

    try:
        services.deliver(services.members(None), kind=kind, title=title, body=body, url=url, source_key=key, group_key=group, tone=tone)
    except Exception:  # noqa: BLE001 - a notice never breaks what caused it
        logger.warning("Administration notice %s failed", kind, exc_info=True)


def _page(organization_id) -> str:
    return f"/sistema/organizacoes/{organization_id}/" if organization_id else BILLING


def organization_created(sender, instance, created, raw=False, **kwargs):
    from apps.orgs.services import DEFAULT_SLUG

    if created and not raw and instance.slug != DEFAULT_SLUG:
        tell("admin_customer", f"Nova organização: {instance.name}", url=_page(instance.pk), key=f"org:{instance.pk}")


def agent(job) -> None:
    """The supervisor answered: an agent went up, failed or was removed."""
    node = job.node
    if node is None:
        return
    organization = node.organization
    accounts = ", ".join(node.accounts.order_by("label").values_list("label", flat=True))
    place = job.docker_host.name if job.docker_host_id else ""
    body = " · ".join(part for part in (accounts or node.name, place) if part)
    who, url, key = getattr(organization, "name", "—"), _page(node.organization_id), f"agent:{job.pk}"
    if job.status == "failed":
        what = "não subiu" if job.action == "create" else "não foi removido"
        tell("admin_agent", f"Agente {what}: {who}", f"{body} · {job.message[:140]}", url=url, key=key, tone="bad")
    elif job.action == "create":
        tell("admin_agent", f"Agente criado: {who}", body, url=url, key=key, tone="good")
    elif not node.active:
        tell("admin_agent", f"Agente removido: {who}", body, url=url, key=key)


def no_room(organization, reason: str) -> None:
    tell("admin_machine", f"Sem vaga para {organization.name}", reason, url=MACHINES, group="no-room", tone="bad")


_PAYMENTS = {
    "PAYMENT_CONFIRMED": ("Pagamento recebido", "good"), "PAYMENT_RECEIVED": ("Pagamento recebido", "good"),
    "PAYMENT_OVERDUE": ("Pagamento vencido", "warn"), "PAYMENT_REFUNDED": ("Devolução concluída", ""),
    "PAYMENT_REFUND_DENIED": ("Devolução negada", "bad"),
    "PAYMENT_CHARGEBACK_REQUESTED": ("Contestação no cartão", "bad"), "PAYMENT_CREDIT_CARD_CAPTURE_REFUSED": ("Cartão recusado", "warn"),
    "PAYMENT_REPROVED_BY_RISK_ANALYSIS": ("Pagamento barrado pelo Asaas", "warn"),
    "SUBSCRIPTION_DELETED": ("Assinatura encerrada", "warn"), "SUBSCRIPTION_INACTIVATED": ("Assinatura encerrada", "warn"),
}


def payment(event: str, obj: dict, organization, result: str) -> None:
    if event not in _PAYMENTS or result in ("already-paid", "already-undone", "already-settled", "old-subscription", "duplicate"):
        return
    from apps.billing import plans

    title, tone = _PAYMENTS[event]
    try:
        amount = plans.brl(obj["value"])
    except Exception:  # noqa: BLE001 - a notice without its value is still a notice
        amount = ""
    name = getattr(organization, "name", "sem organização")
    kind = "ended" if event.startswith("SUBSCRIPTION") else event.lower()
    tell("admin_payment", f"{title}: {name}", amount, url=_page(getattr(organization, "pk", None)), key=f"pay:{obj.get('id')}:{kind}", tone=tone)


def check(now=None) -> None:
    """From the maintenance run: trials that ended, machines that stopped answering or are short of disk."""
    from apps.accounts import platform_hosts
    from apps.accounts.models import PlatformHostSample
    from apps.billing.models import BillingAccount

    now = now or timezone.now()
    for account in BillingAccount.objects.filter(status=BillingAccount.TRIAL, trial_ends_at__lte=now, trial_ends_at__gt=now - timedelta(days=2),
                                                 organization__active=True).select_related("organization"):
        tell("admin_customer", f"Teste encerrado: {account.organization.name}", url=_page(account.organization_id),
             key=f"trial:{account.pk}:{account.trial_ends_at:%Y%m%d%H%M}")
    for machine in platform_hosts.machines():
        seen = machine.last_seen_at
        if not machine.is_online and seen and seen < now - AWAY:
            tell("admin_machine", f"Máquina fora do ar: {machine.name}", f"desde {timezone.localtime(seen):%d/%m %H:%M}", url=MACHINES,
                 key=f"away:{machine.pk}:{seen:%Y%m%d%H%M}", tone="bad")
        sample = PlatformHostSample._base_manager.filter(host=machine, recorded_at__gte=now - timedelta(hours=1)).order_by("-recorded_at").first()
        room = (sample.ikahub.get("headroom") or {}) if sample else {}
        if room.get("disk_total_bytes") and room["disk_free_bytes"] < LOW_DISK * room["disk_total_bytes"]:
            tell("admin_machine", f"Pouco disco: {machine.name}", f"{room['disk_free_bytes'] / 1024**3:.0f} GB livres de "
                 f"{room['disk_total_bytes'] / 1024**3:.0f}", url=MACHINES, key=f"disk:{machine.pk}:{timezone.localdate():%G%V}", tone="bad")
