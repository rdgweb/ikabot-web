"""Billing rules (N-124).

Every organization has a plan row, created the first time it is needed: the default organization is
exempt, any other starts a 7-day trial (4 active sub-accounts). A paid plan covers up to the next due
date; 3 days after it the agents stop receiving jobs (nothing is deleted), 30 days after it the
organization only reads. Paying puts everything back at once.
"""
from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import plans
from .models import BillingAccount, BillingEvent

logger = logging.getLogger(__name__)


@dataclass
class State:
    code: str                 # exempt | trial | active | overdue | paused | read_only
    label: str
    allows_work: bool
    read_only: bool
    limit: int | None         # active sub-accounts allowed; None = no limit
    ends_at: datetime | None  # end of the trial or of the paid period


def account_for(organization) -> BillingAccount | None:
    if organization is None:
        return None
    found = BillingAccount.objects.filter(organization=organization).first()
    if found is not None:
        return found
    from apps.orgs.services import DEFAULT_SLUG

    if organization.slug == DEFAULT_SLUG:
        fields = {"status": BillingAccount.EXEMPT, "limit": 0}
    else:
        start = organization.created_at or timezone.now()
        fields = {"status": BillingAccount.TRIAL, "limit": plans.TRIAL_LIMIT,
                  "trial_ends_at": start + timedelta(days=plans.TRIAL_DAYS)}
    try:
        with transaction.atomic():
            return BillingAccount.objects.create(organization=organization, **fields)
    except IntegrityError:
        return BillingAccount.objects.get(organization=organization)


def state_of(account: BillingAccount | None, now: datetime | None = None) -> State:
    now = now or timezone.now()
    if account is None or account.status == BillingAccount.EXEMPT:
        return State("exempt", "Isenta", True, False, None, None)
    paid = account.paid_until is not None and account.status in (BillingAccount.ACTIVE, BillingAccount.CANCELED)
    end = account.paid_until if paid else account.trial_ends_at
    limit = account.limit if paid else plans.TRIAL_LIMIT
    if end is None:
        return State("paused", "Período do plano não definido", False, True, limit, None)
    if now < end:
        if paid:
            label = "Cancelada · vale até o fim do período" if account.status == BillingAccount.CANCELED else "Assinatura ativa"
            return State("active", label, True, False, limit, end)
        return State("trial", "Teste grátis", True, False, limit, end)
    late = now - end
    if paid and account.status == BillingAccount.ACTIVE and late <= timedelta(days=plans.GRACE_DAYS):
        return State("overdue", "Pagamento em atraso", True, False, limit, end)
    if late <= timedelta(days=plans.READ_ONLY_DAYS):
        label = "Teste encerrado" if not paid else ("Plano encerrado" if account.status == BillingAccount.CANCELED else "Pausada por falta de pagamento")
        return State("paused", label, False, False, limit, end)
    return State("read_only", "Somente leitura", False, True, limit, end)


def state_for(organization, now=None) -> State:
    state = state_of(account_for(organization), now)
    if organization is not None and not getattr(organization, "active", True):
        # N-203: paused by the system's administrator: its agents get no jobs and its add-ons end
        return State("paused", "Pausada pelo administrador", False, False, state.limit, state.ends_at)
    return state


def free_addons(account: BillingAccount | None, now: datetime | None = None) -> tuple[bool, datetime | None, str]:
    """N-203: the platform's proxies and agent without charge — during the free trial (they end with it), for an
    exempt organization, or until the date the system's administrator set (they end on it). (free, end, why)."""
    if account is None:
        return False, None, ""
    now = now or timezone.now()
    if account.addons_free_until and now <= account.addons_free_until:
        return True, account.addons_free_until, "cortesia"
    code = state_of(account, now).code
    if code == "exempt":
        return True, None, "isenta"
    if code == "trial":
        return True, None, "teste"
    return False, None, ""


BILLING_OPEN_KEY = "billing.subscriptions_open"


def billing_open() -> bool:
    """N-208: may customers see the plan and subscribe? Off (the default) during the beta: the system's administrator
    gives days and courtesies in Organizações; the plan's tab, prices and "assine" leave every customer page."""
    from apps.settings_app.utils import get_setting

    return get_setting(BILLING_OPEN_KEY, "0") == "1"


def set_billing_open(on: bool) -> None:
    from apps.settings_app.utils import set_setting

    set_setting(BILLING_OPEN_KEY, "1" if on else "0")


def allows_work(organization) -> bool:
    """May this organization's agents receive jobs now? (no organization: the platform's own)."""
    if organization is None:
        return True
    return state_for(organization).allows_work


def active_subaccounts(organization) -> int:
    from apps.accounts.models import GameAccount

    return GameAccount._base_manager.filter(
        account__organization=organization, active=True, blocked=False, account__active=True,
    ).count()


def room_for(organization, more: int = 1) -> bool:
    """Can `more` sub-accounts be turned on without going over the plan?"""
    if organization is None:
        return True
    limit = state_for(organization).limit
    return limit is None or active_subaccounts(organization) + more <= limit


def limit_message(organization) -> str:
    limit = state_for(organization).limit
    return f"Seu plano cobre {limit} subcontas ativas. Pause outra ou suba de faixa em Minha organização > Plano."


# --- Asaas notices -----------------------------------------------------------------------------

def _add_month(day: date) -> date:
    month = day.month % 12 + 1
    year = day.year + (day.month == 12)
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))


def local(moment: datetime) -> datetime:
    """The hub's own time zone, never the visitor's (N-406): a period ends at 23:59:59 here, which is already the
    next day further east -- read there, every renewal would gain a day."""
    return timezone.localtime(moment, timezone.get_default_timezone())


def _end_of(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(23, 59, 59)), timezone.get_default_timezone())


def _find(obj: dict) -> BillingAccount | None:
    subscription = obj.get("subscription") if obj.get("object") == "payment" else obj.get("id")
    if subscription:
        found = BillingAccount.objects.filter(subscription_id=subscription).first()
        if found:
            return found
    link = obj.get("paymentLink")
    if link:
        found = BillingAccount.objects.filter(link_id=link).first()
        if found:
            return found
    customer = obj.get("customer")
    if customer:
        matches = list(BillingAccount.objects.filter(customer_id=customer)[:2])
        if len(matches) == 1:
            return matches[0]
    return None


def handle_event(payload: dict) -> str:
    """Apply one notice once. Returns what happened, for the log."""
    event_id = str(payload.get("id") or "")
    event = str(payload.get("event") or "")
    obj = payload.get("payment") or payload.get("subscription") or {}
    if not event_id or not event:
        return "ignored"
    keep = {key: obj.get(key) for key in ("object", "id", "subscription", "paymentLink", "customer", "value",
                                          "status", "dueDate", "billingType") if obj.get(key) is not None}
    with transaction.atomic():
        try:
            record = BillingEvent.objects.create(event_id=event_id[:120], event=event[:64], data=keep)
        except IntegrityError:
            return "duplicate"
        account = _find(obj)
        if account is None:
            return "unknown"
        account = BillingAccount.objects.select_for_update().get(pk=account.pk)
        record.organization_id = account.organization_id
        record.save(update_fields=["organization"])
        result = _apply(account, event, obj)
        from .service_mail import payment
        payment(account, event, obj)
    logger.info("Asaas %s for organization %s: %s", event, account.organization_id, result)
    return result


def _apply(account: BillingAccount, event: str, obj: dict) -> str:
    fields = []
    if obj.get("customer") and account.customer_id != obj["customer"]:
        account.customer_id = obj["customer"]
        fields.append("customer_id")
    subscription = obj.get("subscription") if obj.get("object") == "payment" else obj.get("id")
    if subscription and event.startswith(("PAYMENT_", "SUBSCRIPTION_CREATED", "SUBSCRIPTION_UPDATED")) and account.subscription_id != subscription:
        account.subscription_id = subscription
        fields.append("subscription_id")
        if account.link_limit:
            account.limit, account.price = account.link_limit, plans.price_for(account.link_limit)
            fields += ["limit", "price"]
    result = "linked" if fields else "seen"

    is_upgrade = bool(obj.get("object") == "payment" and account.upgrade_payment_id and obj.get("id") == account.upgrade_payment_id)
    agent_account = _agent_charge(account, obj)
    if agent_account is not None:
        if event in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED"):
            result = _finish_agent_charge(account, agent_account)
        elif event in ("PAYMENT_DELETED", "PAYMENT_REFUNDED"):
            agent_account.platform_agent_payment_id, agent_account.platform_agent_payment_url = "", ""
            agent_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
            result = "agent-dropped"
        else:
            result = "agent-" + event.lower()
    elif is_upgrade:
        if event in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED"):
            result = _finish_upgrade(account, fields)
        elif event in ("PAYMENT_DELETED", "PAYMENT_REFUNDED"):
            _clear_upgrade(account, fields)
            result = "upgrade-dropped"
        else:
            result = "upgrade-" + event.lower()
    elif event in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED") and (obj.get("subscription") or obj.get("paymentLink")):
        due = _parse_day(obj.get("dueDate")) or local(timezone.now()).date()
        until = _end_of(_add_month(due))
        if account.paid_until is None or until > account.paid_until:
            account.paid_until = until
            fields.append("paid_until")
        if account.status != BillingAccount.ACTIVE:
            account.status = BillingAccount.ACTIVE
            fields.append("status")
        from apps.accounts import platform_agent
        from apps.proxy.platform import end_due, mark_billed

        end_due(account.organization, include_held=False)   # N-129: add-ons switched off end with the old period (not the ones just paid for)
        platform_agent.end_due(account.organization, include_held=False)
        billed = mark_billed(account.organization) + platform_agent.mark_billed(account.organization)
        if billed and account.subscription_id:
            from . import asaas

            try:                                        # charged once now: the ones switched off leave the next charge
                asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
            except asaas.AsaasError:
                logger.warning("Subscription value of organization %s not refreshed after the add-ons were charged", account.organization_id)
        if account.pending_limit:                       # the lower tier chosen before starts with the new period
            account.limit, account.price, account.pending_limit = account.pending_limit, plans.price_for(account.pending_limit), None
            fields += ["limit", "price", "pending_limit"]
            paused = pause_beyond(account.organization, account.limit)
            if paused:
                _notify(account, f"ℹ️ IkaHub: a faixa mudou para até {account.limit} subcontas; {paused} subconta(s) foram pausadas.")
        result = "paid"
        _notify(account, f"✅ IkaHub: pagamento confirmado. Plano ativo até {local(account.paid_until):%d/%m/%Y}.")
    elif event == "PAYMENT_OVERDUE" and (obj.get("subscription") or obj.get("paymentLink")):
        result = "overdue"
        _notify(account, "⚠️ IkaHub: o pagamento do plano venceu. Os jobs pausam em 3 dias se ele não for pago. "
                         "Veja em Minha organização > Plano.")
    elif event == "PAYMENT_REFUNDED":
        due = _parse_day(obj.get("dueDate"))
        if due and account.paid_until and account.paid_until > _end_of(due):
            account.paid_until = _end_of(due)
            fields.append("paid_until")
        result = "refunded"
    elif event in ("SUBSCRIPTION_DELETED", "SUBSCRIPTION_INACTIVATED"):
        if account.status == BillingAccount.ACTIVE:
            account.status = BillingAccount.CANCELED
            fields.append("status")
        if account.paid_until:
            from apps.proxy.platform import schedule_all_off

            schedule_all_off(account.organization, account.paid_until)    # N-129: add-ons end with the paid period
            from apps.accounts.platform_agent import schedule_all_off as agents_off

            agents_off(account.organization, account.paid_until)
        result = "canceled"
    if fields:
        account.save(update_fields=list(dict.fromkeys(fields)) + ["updated_at"])
    return result


def _parse_day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _notify(account: BillingAccount, text: str) -> None:
    """The organization's own Telegram chat, when it has one. Never breaks the notice."""
    try:                                     # N-235: and the bell (and e-mail) of its people
        from apps.notifications.services import for_organization

        plain = text.split(":", 1)[1].strip() if text.startswith(("ℹ️ IkaHub:", "✅ IkaHub:", "⚠️ IkaHub:")) else text
        title = plain.split(". ")[0][:170]
        for_organization(account.organization, "billing", title[:1].upper() + title[1:], plain, url="/organizacao/plano/")
    except Exception:  # noqa: BLE001
        logger.warning("Billing notice to the bell failed for organization %s", account.organization_id)
    try:
        from apps.telegram.services.bot_api import send_message
        from apps.telegram.services.config import organization_config, platform_bot

        if not platform_bot().is_active:
            return
        config = organization_config(account.organization)
        if config is not None and config.chat_id:
            send_message(config.chat_id, text)
    except Exception:  # noqa: BLE001
        logger.warning("Billing notice to Telegram failed for organization %s", account.organization_id)


# --- Changing tier (N-124) ---------------------------------------------------------------------

def period_of(account: BillingAccount):
    """(start, end) of the period already paid."""
    end = account.paid_until
    start_day = _sub_month(local(end).date())
    return _end_of(start_day), end


def _sub_month(day: date) -> date:
    month = 12 if day.month == 1 else day.month - 1
    year = day.year - 1 if day.month == 1 else day.year
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))


def upgrade_cost(account: BillingAccount, limit: int, now=None):
    if not account.paid_until or limit <= account.limit:
        return plans.Decimal("0.00")
    start, end = period_of(account)
    return plans.prorated(account.limit, limit, start, end, now or timezone.now())


def change_tier(account: BillingAccount, organization, limit: int, *, now=None) -> dict:
    """Going up: charge the prorated difference (the tier is raised when it is paid). Going down: from the
    next due date. The same tier: undo what was waiting. Returns what happened."""
    from . import asaas

    now = now or timezone.now()
    description = f"IkaHub — até {limit} subcontas"
    if limit == account.limit:
        undone = []
        if account.pending_limit:
            account.pending_limit = None
            undone.append("pending_limit")
            asaas.update_subscription_value(account.subscription_id, monthly_value(account, limit), description)
        if account.upgrade_payment_id:
            _drop_upgrade_charge(account, undone)
        if undone:
            account.save(update_fields=undone + ["updated_at"])
        return {"kind": "kept"}
    if limit < account.limit:
        if account.upgrade_payment_id:
            fields = []
            _drop_upgrade_charge(account, fields)
        asaas.update_subscription_value(account.subscription_id, monthly_value(account, limit), description)
        account.pending_limit = limit
        account.save(update_fields=["pending_limit", "upgrade_payment_id", "upgrade_limit", "upgrade_url", "upgrade_value", "updated_at"])
        return {"kind": "down", "when": account.paid_until}
    cost = upgrade_cost(account, limit, now)
    if cost < plans.MIN_CHARGE:                         # a few cents at the end of the period: up at once
        asaas.update_subscription_value(account.subscription_id, monthly_value(account, limit), description)
        account.limit, account.price, account.pending_limit = limit, plans.price_for(limit), None
        account.save(update_fields=["limit", "price", "pending_limit", "updated_at"])
        return {"kind": "up-free", "cost": cost}
    if account.upgrade_payment_id:
        fields = []
        _drop_upgrade_charge(account, fields)
    payment_id, url = asaas.create_charge(
        customer_id=account.customer_id, value=cost, reference=f"upgrade:{organization.pk}:{limit}",
        description=f"IkaHub — diferença para até {limit} subcontas até {local(account.paid_until):%d/%m}",
    )
    account.upgrade_payment_id, account.upgrade_url, account.upgrade_limit, account.upgrade_value = payment_id, url, limit, cost
    account.pending_limit = None
    account.save(update_fields=["upgrade_payment_id", "upgrade_url", "upgrade_limit", "upgrade_value", "pending_limit", "updated_at"])
    return {"kind": "up-charge", "cost": cost, "url": url}


def _drop_upgrade_charge(account: BillingAccount, fields: list) -> None:
    from . import asaas

    try:
        asaas.delete_charge(account.upgrade_payment_id)
    except asaas.AsaasError:
        logger.warning("Upgrade charge of organization %s could not be removed", account.organization_id)
    _clear_upgrade(account, fields)


def _clear_upgrade(account: BillingAccount, fields: list) -> None:
    account.upgrade_payment_id, account.upgrade_url, account.upgrade_limit = "", "", None
    account.upgrade_value = plans.Decimal("0.00")
    fields += ["upgrade_payment_id", "upgrade_url", "upgrade_limit", "upgrade_value"]


def _finish_upgrade(account: BillingAccount, fields: list) -> str:
    from . import asaas

    limit = account.upgrade_limit or account.limit
    account.limit, account.price = limit, plans.price_for(limit)
    fields += ["limit", "price"]
    _clear_upgrade(account, fields)
    try:
        asaas.update_subscription_value(account.subscription_id, monthly_value(account, limit), f"IkaHub — até {limit} subcontas")
    except asaas.AsaasError:
        logger.warning("Subscription value of organization %s not updated after the upgrade", account.organization_id)
    _notify(account, f"✅ IkaHub: diferença paga. Sua faixa agora é até {limit} subcontas.")
    return "upgraded"


def pause_beyond(organization, limit: int) -> int:
    """Over the tier: pause the most recent active sub-accounts until it fits. Returns how many."""
    from apps.accounts.models import GameAccount

    active = list(GameAccount._base_manager.filter(account__organization=organization, active=True, blocked=False, account__active=True)
                  .order_by("-created_at").values_list("pk", flat=True))
    extra = active[: max(0, len(active) - limit)]
    if extra:
        GameAccount._base_manager.filter(pk__in=extra).update(active=False, updated_at=timezone.now())
    return len(extra)


# --- Add-ons (N-129) ---------------------------------------------------------------------------

def monthly_value(account: BillingAccount, limit: int | None = None):
    """What the subscription charges each month: the tier plus the add-ons switched on."""
    from apps.proxy.platform import accounts_with_addon

    from apps.accounts.platform_agent import accounts_with_agent

    tier = plans.price_for(limit or account.pending_limit or account.limit)
    return (tier + plans.ADDON_PROXIES * accounts_with_addon(account.organization)
            + plans.ADDON_AGENT * accounts_with_agent(account.organization))


def subscribed(account: BillingAccount) -> bool:
    return bool(account.subscription_id and account.status == BillingAccount.ACTIVE and account.paid_until
                and account.paid_until > timezone.now())


def set_proxy_addon(account: BillingAccount, game_account, on: bool) -> dict:
    """Platform proxies for one GameForge account. On: lent now, the next charge includes them.
    Off: they stay until the paid period ends; the next charge no longer includes them."""
    from apps.proxy import platform

    from . import asaas

    if on:
        paying = subscribed(account)
        free, until, _why = free_addons(account)
        if not paying and not free:
            return {"ok": False, "reason": "Os adicionais precisam de uma assinatura ativa."}
        already = game_account.platform_proxies and not game_account.platform_proxies_ends_at
        if not already and not game_account.platform_proxies and platform.accounts_available() < 1:
            return {"ok": False, "reason": "Os proxies da plataforma estão esgotados no momento."}
        lent = platform.enable(game_account)
        if paying:
            asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
        else:
            # N-203: without charge; a courtesy ends on its date, a trial's end ends them with the trial
            game_account.platform_proxies_ends_at = until
            game_account.save(update_fields=["platform_proxies_ends_at", "updated_at"])
        return {"ok": True, "lent": len(lent), "free": not paying}
    if not game_account.platform_proxies:
        return {"ok": True}
    if subscribed(account):
        if game_account.platform_proxies_billed:
            until = account.paid_until                   # already charged once: off at the end of this period
        else:
            # switched on in this period and never charged: the next monthly charge includes it, so it lasts
            # until the end of that period too (switching on and off is not a way to use it for free)
            until = _end_of(_add_month(local(account.paid_until).date()))
        game_account.platform_proxies_ends_at = until
        game_account.save(update_fields=["platform_proxies_ends_at", "updated_at"])
        asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
        return {"ok": True, "until": until}
    platform.end(game_account)
    return {"ok": True}


# --- Platform agent add-on (N-131) -------------------------------------------------------------

def _agent_charge(account: BillingAccount, obj: dict):
    """The GameForge account whose prorated agent charge this payment is (None when it is not one)."""
    if obj.get("object") != "payment" or not obj.get("id"):
        return None
    from apps.accounts.models import Account

    return Account._base_manager.filter(organization=account.organization, platform_agent_payment_id=obj["id"]).first()


def _finish_agent_charge(account: BillingAccount, game_account) -> str:
    from apps.accounts import platform_agent

    from . import asaas

    game_account.platform_agent_payment_id, game_account.platform_agent_payment_url = "", ""
    game_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
    if not game_account.platform_agent:
        platform_agent.provision(game_account)
    game_account.platform_agent_billed = True                  # this period is paid
    game_account.save(update_fields=["platform_agent_billed", "updated_at"])
    try:
        asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
    except asaas.AsaasError:
        logger.warning("Subscription value of organization %s not updated after the agent charge", account.organization_id)
    _notify(account, f"✅ IkaHub: pagamento confirmado. O agente da plataforma de {game_account.label} está sendo criado.")
    return "agent-on"


def set_agent_addon(account: BillingAccount, game_account, on: bool, *, now=None) -> dict:
    """The platform runs this account's agent. On: the prorated month (when R$ 5,00 or more) is paid
    first, then the agent is created; below that it starts at once and the next monthly charge includes it.
    Off: same rule as the other add-ons."""
    from apps.accounts import platform_agent

    from . import asaas

    now = now or timezone.now()
    if on and not subscribed(account):
        free, until, _why = free_addons(account, now)
        if not free:
            return {"ok": False, "reason": "Os adicionais precisam de uma assinatura ativa."}
        # N-203: without charge (trial, exempt or the administrator's courtesy)
        if game_account.platform_agent and not game_account.platform_agent_ends_at:
            return {"ok": True, "kind": "already"}
        if not game_account.platform_agent:
            reason = platform_agent.why_not(game_account)
            if reason:
                return {"ok": False, "reason": reason}
            platform_agent.provision(game_account)
        game_account.platform_agent_ends_at = until
        game_account.platform_agent_billed = False
        game_account.save(update_fields=["platform_agent_ends_at", "platform_agent_billed", "updated_at"])
        return {"ok": True, "kind": "on", "free": True}
    if on:
        if not subscribed(account):
            return {"ok": False, "reason": "Os adicionais precisam de uma assinatura ativa."}
        if game_account.platform_agent and not game_account.platform_agent_ends_at:
            return {"ok": True, "kind": "already"}
        if game_account.platform_agent and game_account.platform_agent_ends_at:
            game_account.platform_agent_ends_at = None          # switched back on before it ended
            game_account.save(update_fields=["platform_agent_ends_at", "updated_at"])
            asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
            return {"ok": True, "kind": "on"}
        reason = platform_agent.why_not(game_account)
        if reason:
            return {"ok": False, "reason": reason}
        start, end = period_of(account)
        cost = _prorated_addon(plans.ADDON_AGENT, start, end, now)
        if cost >= plans.MIN_CHARGE:
            payment_id, url = asaas.create_charge(
                customer_id=account.customer_id, value=cost, reference=f"agent:{account.organization_id}:{game_account.pk}",
                description=f"IkaHub — agente da plataforma para {game_account.label} até {local(account.paid_until):%d/%m}",
            )
            game_account.platform_agent_payment_id, game_account.platform_agent_payment_url = payment_id, url
            game_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
            return {"ok": True, "kind": "charge", "cost": cost, "url": url}
        platform_agent.provision(game_account)
        game_account.platform_agent_billed = False
        game_account.save(update_fields=["platform_agent_billed", "updated_at"])
        asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
        return {"ok": True, "kind": "on"}
    if game_account.platform_agent_payment_id and not game_account.platform_agent:
        try:
            asaas.delete_charge(game_account.platform_agent_payment_id)
        except asaas.AsaasError:
            pass
        game_account.platform_agent_payment_id, game_account.platform_agent_payment_url = "", ""
        game_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
        return {"ok": True, "kind": "dropped"}
    if not game_account.platform_agent:
        return {"ok": True, "kind": "off"}
    if subscribed(account):
        until = account.paid_until if game_account.platform_agent_billed else _end_of(_add_month(local(account.paid_until).date()))
        game_account.platform_agent_ends_at = until
        game_account.save(update_fields=["platform_agent_ends_at", "updated_at"])
        asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
        return {"ok": True, "kind": "off", "until": until}
    platform_agent.end(game_account)
    return {"ok": True, "kind": "off"}


def _prorated_addon(price, start, end, now):
    from decimal import ROUND_HALF_UP

    total = (end - start).total_seconds()
    left = (end - now).total_seconds()
    if total <= 0 or left <= 0:
        return plans.Decimal("0.00")
    return (price * plans.Decimal(min(left, total) / total)).quantize(plans.Decimal("0.01"), rounding=ROUND_HALF_UP)
