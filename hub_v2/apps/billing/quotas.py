"""N-301: how much of the platform one organization may take. Three limits, each checked where it is used:

- active sub-accounts: the plan's (services.room_for);
- GameForge accounts using the platform's agent or proxies: here (a free trial has a default; an organization may have its
  own number; a paid plan pays for each one, so it has none unless set);
- the platform's own room: the machines (accounts.platform_hosts) and the proxy pool.
"""
from __future__ import annotations

from .models import BillingAccount
from .services import account_for, state_of

TRIAL_LOBBIES_KEY = "billing.trial_platform_lobbies"
TRIAL_LOBBIES = 2


def plan_lock(organization) -> None:
    """Two requests for the last room of a plan go one at a time (call inside a transaction)."""
    if organization is None:
        return
    billing = account_for(organization)
    list(BillingAccount.objects.select_for_update().filter(pk=billing.pk).values_list("pk", flat=True))


def trial_lobbies() -> int:
    from apps.settings_app.utils import get_int_setting

    return max(0, get_int_setting(TRIAL_LOBBIES_KEY, TRIAL_LOBBIES))


def platform_limit(organization) -> int | None:
    """Accounts that may use the platform's resources; None = no limit of its own."""
    billing = account_for(organization)
    if billing is None:
        return None
    if billing.platform_lobby_limit is not None:
        return billing.platform_lobby_limit
    return trial_lobbies() if state_of(billing).code == "trial" else None


def platform_in_use(organization, *, but=None) -> int:
    from django.db.models import Q
    from django.utils import timezone

    from apps.accounts.models import Account, PlatformReservation

    accounts = Account._base_manager.filter(organization=organization).filter(Q(platform_agent=True) | Q(platform_proxies=True))
    held = PlatformReservation._base_manager.filter(organization=organization, ended_at__isnull=True, expires_at__gt=timezone.now())
    if but is not None:                              # the account being switched on, and the reservation it arrives with
        accounts = accounts.exclude(pk=but.pk)
        held = held.exclude(node_id=but.node_id)
    return accounts.count() + held.count()


def platform_refusal(organization, account=None) -> str:
    """Why this organization can't take one more ('' when it can). An account already using them is never refused."""
    if account is not None and (account.platform_agent or account.platform_proxies):
        return ""
    limit = platform_limit(organization)
    if limit is None or platform_in_use(organization, but=account) < limit:
        return ""
    if limit == 0:
        return "Agente e proxies da plataforma não estão liberados para esta organização."
    return (f"Limite de {limit} conta{'s' if limit != 1 else ''} GameForge com agente ou proxies da plataforma. "
            f"Desligue em outra conta para usar nesta.")
