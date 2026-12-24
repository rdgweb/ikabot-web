"""N-226: the platform's agent and proxy held for an organization before it registers the GameForge account.

One reservation at a time per organization, on its waiting node. It holds a slot on a machine and one healthy proxy
for a day; registering the account on that node uses both. Nothing is charged for holding: the charge starts with the
account. Unused, everything goes back by itself.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import platform_hosts

HOURS = 24


def live(node=None, organization=None):
    from .models import PlatformReservation

    found = PlatformReservation._base_manager.filter(ended_at__isnull=True, expires_at__gt=timezone.now()).select_related("node")
    if node is not None:
        found = found.filter(node=node)
    if organization is not None:
        found = found.filter(organization=organization)
    return found.order_by("-created_at").first()


def held_proxy(node):
    """The proxy waiting with this node: still the platform's (the customer never sees it), kept out of the pool."""
    from apps.proxy.models import ProxyProfile
    from apps.proxy.platform import _platform_org

    if node is None:
        return None
    return ProxyProfile._base_manager.filter(assigned_node=node, organization=_platform_org(), lent_to__isnull=True).first()


class NoRoom(ValueError):
    """The platform itself is full: whoever runs it needs to know."""


def reserve(organization, user=None):
    """The organization's reservation (the live one, or a new one). ValueError says why there is none."""
    try:
        return _reserve(organization, user)
    except NoRoom as exc:
        from apps.notifications import admin

        admin.no_room(organization, str(exc))
        raise


def _reserve(organization, user):
    from apps.billing.quotas import plan_lock, platform_refusal
    from apps.proxy import platform as proxies
    from apps.proxy.ownership import blocked_addresses

    from . import platform_agent
    from .models import PlatformReservation

    release_expired()
    with transaction.atomic():
        platform_hosts.lock()
        plan_lock(organization)
        current = live(organization=organization)
        if current is not None:
            return current
        refusal = platform_refusal(organization)
        if refusal:
            raise ValueError(refusal)
        joins = platform_agent.shared_agent(organization)      # N-301: the trial's second account goes to the agent already there
        machine, why = (joins.docker_host, f"Mesmo agente: {joins.name}") if joins is not None else platform_hosts.choose()
        if machine is None:
            raise NoRoom(platform_agent.FULL)
        if proxies.accounts_available() < 1:
            raise NoRoom("Os proxies da plataforma estão esgotados no momento.")
        node = platform_agent.waiting_node(organization)
        blocked = blocked_addresses(node=node)
        proxy = next((item for item in proxies.platform_free().select_for_update() if item.address not in blocked), None)
        if proxy is None:
            raise ValueError("Os proxies da plataforma estão esgotados no momento.")
        proxy.assigned_node = node
        proxy.save(update_fields=["assigned_node"])
        return PlatformReservation._base_manager.create(
            organization=organization, node=node, docker_host=machine, joins=joins, requested_by=user, choice=why,
            expires_at=timezone.now() + timedelta(hours=HOURS))


def _free_proxy(node) -> None:
    """The proxy goes back as new: no lobby ever left through it."""
    from apps.proxy.ownership import release

    proxy = held_proxy(node)
    if proxy is None:
        return
    proxy.assigned_node = None
    proxy.save(update_fields=["assigned_node"])
    release(proxy)


def end(reservation, outcome: str) -> None:
    with transaction.atomic():
        from .models import PlatformReservation

        if not PlatformReservation._base_manager.filter(pk=reservation.pk, ended_at__isnull=True).update(
                ended_at=timezone.now(), outcome=outcome, updated_at=timezone.now()):
            return
        if outcome != "used":
            _free_proxy(reservation.node)


def use(node) -> None:
    """The account arrived on the node: the reservation did its job (its proxy is the account's by now)."""
    found = live(node=node)
    if found is not None:
        end(found, "used")


def release_expired(now=None) -> int:
    """Past the time, or of an organization whose plan no longer allows work."""
    from apps.billing.services import state_for

    from .models import PlatformReservation

    now = now or timezone.now()
    ended = 0
    for item in PlatformReservation._base_manager.filter(ended_at__isnull=True).select_related("organization", "node"):
        if item.expires_at <= now or not state_for(item.organization, now).allows_work:
            end(item, "expired")
            ended += 1
    return ended


def on_reservation_deleted(sender, instance, **kwargs):
    """Its node or organization is being deleted: the proxy must not be left with nobody."""
    if instance.ended_at is None and instance.node_id:
        _free_proxy(instance.node)
