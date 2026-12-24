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
                                          "status", "dueDate", "billingType", "invoiceUrl") if obj.get(key) is not None}
    with transaction.atomic():
        try:
            record = BillingEvent.objects.create(event_id=event_id[:120], event=event[:64], data=keep)
        except IntegrityError:
            return "duplicate"
        account = _find(obj)
        if account is None:
            from apps.notifications import admin

            admin.payment(event, obj, None, "unknown")
            return "unknown"
        account = BillingAccount.objects.select_for_update().get(pk=account.pk)
        record.organization_id = account.organization_id
        record.save(update_fields=["organization"])
        from .ledger import late
        from .service_mail import payment

        result = late(record, obj)                   # N-231: the same payment told again, or out of order
        if not result:
            result = _apply(account, event, obj)
            payment(account, event, obj)
            if event in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED"):       # what this payment was for, as it was that day
                record.data["what"] = _paid_for(account, result)
                record.save(update_fields=["data"])
    from apps.notifications import admin

    admin.payment(event, obj, account.organization, result)
    logger.info("Asaas %s for organization %s: %s", event, account.organization_id, result)
    return result


def _paid_for(account: BillingAccount, result: str) -> str:
    if result == "agent-on":
        return "Agente da plataforma até o fim do período"
    if result == "upgraded":
        return f"Diferença para até {account.limit} subcontas"
    return f"Até {account.limit} subcontas{addons_text(account)}"


def _apply(account: BillingAccount, event: str, obj: dict) -> str:
    fields = []
    if obj.get("customer") and account.customer_id != obj["customer"]:
        account.customer_id = obj["customer"]
        fields.append("customer_id")
    subscription = obj.get("subscription") if obj.get("object") == "payment" else obj.get("id")
    from .ledger import ENDED, told

    gone = told(account.organization_id, ENDED, subscription)       # N-231: a subscription already ended never comes back
    if (subscription and event.startswith(("PAYMENT_", "SUBSCRIPTION_CREATED", "SUBSCRIPTION_UPDATED")) and not gone
            and account.subscription_id != subscription
            and (not account.subscription_id or account.status != BillingAccount.ACTIVE or obj.get("paymentLink") == account.link_id != "")):
        account.subscription_id = subscription
        fields.append("subscription_id")
        if account.link_limit and not (account.paid_until and account.paid_until > timezone.now()):
            account.limit, account.price = account.link_limit, plans.price_for(account.link_limit)
            fields += ["limit", "price"]
    result, choice = "linked" if fields else "seen", None
    monthly = bool(obj.get("subscription") or obj.get("paymentLink"))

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
    elif event in ("PAYMENT_CONFIRMED", "PAYMENT_RECEIVED") and monthly:
        if account.link_limit and account.subscription_id == subscription:
            # the first payment of the link: its tier starts now (one chosen inside a period still paid waited for it)
            account.limit, account.price = account.link_limit, plans.price_for(account.link_limit)
            account.link_id, account.link_url, account.link_limit, account.link_value = "", "", None, None
            choice, account.link_choice = account.link_choice, {}
            fields += ["limit", "price", "link_id", "link_url", "link_limit", "link_value", "link_choice"]
        due = _parse_day(obj.get("dueDate")) or local(timezone.now()).date()
        until = _end_of(_add_month(due))
        if account.paid_until is None or until > account.paid_until:
            account.paid_until = until
            fields.append("paid_until")
        status = BillingAccount.CANCELED if gone else BillingAccount.ACTIVE      # paid after canceling: its period, no renewal
        if account.status != status:
            account.status = status
            fields.append("status")
        if choice:
            account.save(update_fields=list(dict.fromkeys(fields)) + ["updated_at"])
            apply_choice(account, choice)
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
    elif event == "PAYMENT_OVERDUE" and monthly:
        result = "overdue"
        _notify(account, "⚠️ IkaHub: o pagamento do plano venceu. Os jobs pausam em 3 dias se ele não for pago. "
                         "Veja em Minha organização > Plano.")
    elif event in ("PAYMENT_REFUNDED", "PAYMENT_CHARGEBACK_REQUESTED") and monthly:
        due = _parse_day(obj.get("dueDate"))
        if due and account.paid_until and account.paid_until > _end_of(due):
            account.paid_until = _end_of(due)
            fields.append("paid_until")
        result = "refunded"
    elif event in ENDED and subscription != account.subscription_id:
        result = "old-subscription"                  # an earlier one ending says nothing about the current one
    elif event in ENDED:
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
            + plans.ADDON_AGENT * plans.agents_for(accounts_with_agent(account.organization)))


def addons_text(account: BillingAccount) -> str:
    from apps.accounts.platform_agent import accounts_with_agent
    from apps.proxy.platform import accounts_with_addon

    return addons_words(accounts_with_agent(account.organization), accounts_with_addon(account.organization))


def addons_words(on_platform: int, proxies: int) -> str:
    """What a charge covers, in words: accounts running on the platform and accounts with its proxies."""
    agents = plans.agents_for(on_platform)
    parts = [f"{agents} agente(s) da plataforma"] * bool(agents) + [f"proxies para {proxies} conta(s)"] * bool(proxies)
    return ", com " + " e ".join(parts) if parts else ""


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
        from .quotas import platform_refusal

        refusal = platform_refusal(account.organization, game_account)
        if refusal:
            return {"ok": False, "reason": refusal}
        already = game_account.platform_proxies and not game_account.platform_proxies_ends_at
        from apps.accounts.platform_reserve import held_proxy

        if (not already and not game_account.platform_proxies and held_proxy(game_account.node) is None
                and platform.accounts_available() < 1):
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


# --- Contracting (N-239): what was chosen before paying, and giving up in the first 7 days (N-231) ---

def current_choice(organization) -> dict:
    from apps.accounts.models import Account

    return {str(row.pk): {"agent": row.platform_agent, "proxies": row.platform_proxies}
            for row in Account._base_manager.filter(organization=organization, active=True).order_by("label")}


def choice_value(limit: int, choice: dict):
    return (plans.price_for(limit) + plans.ADDON_AGENT * plans.agents_for(sum(1 for row in choice.values() if row["agent"]))
            + plans.ADDON_PROXIES * sum(1 for row in choice.values() if row["proxies"]))


def choice_refusal(organization, choice: dict) -> str:
    """Is there room for what was chosen? Told before the payment, not after it."""
    from apps.accounts import platform_agent
    from apps.proxy.platform import accounts_available

    now = current_choice(organization)
    agents = sum(1 for key, row in choice.items() if row["agent"] and not now.get(key, {}).get("agent"))
    proxies = sum(1 for key, row in choice.items() if row["proxies"] and not now.get(key, {}).get("proxies"))
    if plans.agents_for(max(0, agents - platform_agent.seats_left(organization))) > platform_agent.slots_left():
        return platform_agent.FULL
    return "Os proxies da plataforma estão esgotados no momento." if proxies > accounts_available() else ""


def apply_choice(account: BillingAccount, choice: dict) -> None:
    """The first payment arrived: each account goes to where it was said to run. What can't be done is told to the platform."""
    from apps.accounts import platform_agent
    from apps.accounts.models import Account
    from apps.notifications import admin
    from apps.proxy import platform as proxies

    for lobby in Account._base_manager.filter(organization=account.organization, pk__in=list(choice)):
        want = choice[str(lobby.pk)]
        try:
            with transaction.atomic():
                if lobby.platform_agent and not want["agent"]:
                    platform_agent.end(lobby)
                if want["proxies"]:
                    proxies.enable(lobby)
                elif lobby.platform_proxies:
                    proxies.end(lobby)
                if want["agent"] and lobby.platform_agent:
                    Account._base_manager.filter(pk=lobby.pk).update(platform_agent_ends_at=None)
                elif want["agent"]:
                    platform_agent.provision(lobby)
        except Exception as exc:  # noqa: BLE001 - the payment stands; one account never stops the others
            logger.exception("The choice for account %s could not be applied", lobby.pk)
            admin.tell("admin_agent", f"Conta paga sem agente: {account.organization.name}", f"{lobby.label} · {str(exc)[:160]}",
                       url=f"/sistema/organizacoes/{account.organization_id}/", tone="bad")


def withdraw(account: BillingAccount, now=None) -> dict | None:
    """Give up in the first 7 days: the subscription and its add-ons end now and everything paid goes back to who paid.
    None when it is over (or already asked)."""
    from apps.accounts.platform_agent import schedule_all_off as agents_off
    from apps.notifications import admin
    from apps.proxy.platform import schedule_all_off

    from . import asaas
    from .ledger import withdrawal

    now = now or timezone.now()
    found = withdrawal(account, now)
    if found is None or not BillingAccount.objects.filter(pk=account.pk, refund_asked_at__isnull=True).update(refund_asked_at=now):
        return None                                          # two clicks: only one goes on
    try:
        if account.status == BillingAccount.ACTIVE:
            asaas.cancel_subscription(account.subscription_id)
    except asaas.AsaasError:
        BillingAccount.objects.filter(pk=account.pk).update(refund_asked_at=None)
        raise
    account.refund_asked_at, account.status, account.paid_until = now, BillingAccount.CANCELED, now
    pending = []
    for row in found["rows"]:
        try:
            account.refund_url = asaas.refund(row["id"], row["type"], "Desistência em até 7 dias") or account.refund_url
        except asaas.AsaasError as exc:
            pending.append(f"{plans.brl(row['value'] or 0)}: {exc}")
    account.save(update_fields=["refund_asked_at", "status", "paid_until", "refund_url", "updated_at"])
    schedule_all_off(account.organization, now)
    agents_off(account.organization, now)
    admin.tell("admin_payment", f"{'Devolução pendente' if pending else 'Desistência'}: {account.organization.name}",
               "; ".join(pending) or f"{plans.brl(found['value'])} voltando para quem pagou",
               url=f"/sistema/organizacoes/{account.organization_id}/", key=f"withdraw:{account.pk}:{now:%Y%m%d%H%M%S}",
               tone="bad" if pending else "warn")
    return {**found, "pending": pending}


# --- Platform agent add-on (N-131) -------------------------------------------------------------

def _agent_charge(account: BillingAccount, obj: dict):
    """The GameForge account whose prorated agent charge this payment is (None when it is not one)."""
    if obj.get("object") != "payment" or not obj.get("id"):
        return None
    from apps.accounts.models import Account

    return Account._base_manager.filter(organization=account.organization, platform_agent_payment_id=obj["id"]).first()


def _on_platform(organization):
    from apps.accounts.models import Account

    return Account._base_manager.filter(organization=organization, platform_agent=True)


def _one_more_agent(organization) -> bool:
    """Would one more account on the platform need an agent that this period has not paid for?"""
    using = _on_platform(organization).count()
    return plans.agents_for(using + 1) > plans.agents_for(using)


def _take_seat(account: BillingAccount, game_account) -> None:
    """The account goes to the platform with nothing to pay now. In a place of an agent already charged, this period is
    paid; otherwise the next monthly charge includes it."""
    from apps.accounts import platform_agent

    paid = not _one_more_agent(account.organization) and _on_platform(account.organization).filter(platform_agent_billed=True).exists()
    platform_agent.provision(game_account)
    game_account.platform_agent_billed = paid
    game_account.save(update_fields=["platform_agent_billed", "updated_at"])


def _seat_the_waiting(account: BillingAccount) -> None:
    """The agent just paid for has room: the other accounts waiting for a charge of their own go to it, without paying."""
    from apps.accounts.models import Account

    from . import asaas

    for other in Account._base_manager.filter(organization=account.organization, platform_agent=False).exclude(platform_agent_payment_id=""):
        if _one_more_agent(account.organization):
            return
        try:
            asaas.delete_charge(other.platform_agent_payment_id)
        except asaas.AsaasError:
            continue                                             # perhaps being paid right now: its own payment settles it
        other.platform_agent_payment_id, other.platform_agent_payment_url = "", ""
        other.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
        try:
            with transaction.atomic():
                _take_seat(account, other)
        except Exception:  # noqa: BLE001 - the payment that brought us here stands
            logger.exception("Account %s could not go to the agent just paid", other.pk)


def _finish_agent_charge(account: BillingAccount, game_account) -> str:
    from apps.accounts import platform_agent

    from . import asaas

    game_account.platform_agent_payment_id, game_account.platform_agent_payment_url = "", ""
    game_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
    if not game_account.platform_agent:
        platform_agent.provision(game_account)
    game_account.platform_agent_billed = True                  # this period is paid
    game_account.save(update_fields=["platform_agent_billed", "updated_at"])
    _seat_the_waiting(account)
    try:
        asaas.update_subscription_value(account.subscription_id, monthly_value(account), "IkaHub — plano e adicionais")
    except asaas.AsaasError:
        logger.warning("Subscription value of organization %s not updated after the agent charge", account.organization_id)
    _notify(account, f"✅ IkaHub: pagamento confirmado. {game_account.label} passa a rodar na plataforma.")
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
        cost = _prorated_addon(plans.ADDON_AGENT, start, end, now) if _one_more_agent(account.organization) else 0
        if cost >= plans.MIN_CHARGE:
            payment_id, url = asaas.create_charge(
                customer_id=account.customer_id, value=cost, reference=f"agent:{account.organization_id}:{game_account.pk}",
                description=f"IkaHub — agente da plataforma para {game_account.label} até {local(account.paid_until):%d/%m}",
            )
            game_account.platform_agent_payment_id, game_account.platform_agent_payment_url = payment_id, url
            game_account.save(update_fields=["platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])
            return {"ok": True, "kind": "charge", "cost": cost, "url": url}
        _take_seat(account, game_account)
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
