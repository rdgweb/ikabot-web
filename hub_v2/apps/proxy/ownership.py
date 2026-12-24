"""N-298: a proxy belongs to whoever used it first, for good.

- The first lobby (GameForge account) that gets a proxy becomes its owner; a proxy only a node uses belongs
  to that node. Freed, failing, given back to the platform: it stays with its owner and is never handed to
  another lobby, node or organization. Only "Liberar" on /proxy/ makes it free again.
- The address counts too: the provider changes addresses on its own, and an address some lobby already
  left through is never offered to another one.
- Each proxy keeps its history in ProxyPeriod: a new stretch whenever the address changes or the proxy
  changes hands (in use by a lobby, a node's, parked with its owner, free, out of the provider's list).
"""
from __future__ import annotations

import logging

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.db.models.signals import post_delete, post_save, pre_delete
from django.utils import timezone

logger = logging.getLogger(__name__)

TEST_FIELDS = {"last_test_at", "last_test_status", "last_test_ip", "last_test_latency_ms"}
OWNER_FIELDS = {"owner_account", "owner_node", "owned_since"}


def _models():
    from .models import AccountProxyReservation, ProxyPeriod, ProxyProfile

    return AccountProxyReservation, ProxyPeriod, ProxyProfile


# ── who has it now ───────────────────────────────────────────────────────────

def current_state(proxy) -> tuple[str, object, object]:
    """(state, account, node) of the proxy right now."""
    from apps.accounts.models import Account, Node

    AccountProxyReservation, ProxyPeriod, _ = _models()
    reservation = AccountProxyReservation._base_manager.filter(proxy_profile_id=proxy.pk).select_related("account").first()
    account = reservation.account if reservation else None
    node = Node._base_manager.filter(pk=proxy.assigned_node_id).first() if proxy.assigned_node_id else None
    if not proxy.active:
        if account is None and node is None:
            account = Account._base_manager.filter(pk=proxy.owner_account_id).first() if proxy.owner_account_id else None
            node = Node._base_manager.filter(pk=proxy.owner_node_id).first() if proxy.owner_node_id and account is None else None
        return ProxyPeriod.GONE, account, node
    if account is not None:
        return ProxyPeriod.RESERVED, account, node
    if node is not None:
        return ProxyPeriod.NODE, None, node
    if proxy.owner_account_id or proxy.owner_node_id:
        owner = Account._base_manager.filter(pk=proxy.owner_account_id).first() if proxy.owner_account_id else None
        owner_node = Node._base_manager.filter(pk=proxy.owner_node_id).first() if proxy.owner_node_id and owner is None else None
        return ProxyPeriod.PARKED, owner, owner_node
    return ProxyPeriod.FREE, None, None


def _take(proxy, state, account, node, now) -> None:
    """Whoever uses it now owns it (the first use sets owned_since)."""
    _, ProxyPeriod, ProxyProfile = _models()
    changes = {}
    held = state in (ProxyPeriod.RESERVED, ProxyPeriod.NODE, ProxyPeriod.GONE)
    if held and account is not None and proxy.owner_account_id != account.pk:
        changes["owner_account_id"] = account.pk
    elif held and account is None and node is not None and not proxy.owner_account_id and proxy.owner_node_id != node.pk:
        changes["owner_node_id"] = node.pk
    if held and (account is not None or node is not None) and proxy.owned_since is None:
        changes["owned_since"] = now
    if changes:
        ProxyProfile._base_manager.filter(pk=proxy.pk).update(**changes)
        for field, value in changes.items():
            setattr(proxy, field, value)


def touch(proxy, now=None):
    """Bring the proxy's history up to date: a new stretch if its address or its holder changed."""
    _, ProxyPeriod, _ = _models()
    now = now or timezone.now()
    state, account, node = current_state(proxy)
    _take(proxy, state, account, node, now)
    key = (proxy.address, int(proxy.port or 0), state, getattr(account, "pk", None), getattr(node, "pk", None),
           proxy.organization_id, bool(proxy.lent_to_id))
    current = ProxyPeriod._base_manager.filter(proxy=proxy, ended_at__isnull=True).order_by("-started_at").first()
    if current is not None and (current.address, current.port, current.state, current.account_id, current.node_id,
                                current.organization_id, current.lent) == key:
        return current
    if current is not None:
        current.ended_at = now
        current.save(update_fields=["ended_at"])
    return ProxyPeriod._base_manager.create(
        proxy=proxy, proxy_label=f"P{proxy.pk}", organization_id=proxy.organization_id,
        address=proxy.address, port=int(proxy.port or 0), state=state,
        account=account, account_label=getattr(account, "label", "") or "",
        node=node, node_label=getattr(node, "name", "") or "",
        lent=bool(proxy.lent_to_id), started_at=now,
    )


def sweep(now=None) -> int:
    """Every proxy's history up to date (the maintenance run calls this); returns how many changed."""
    _, ProxyPeriod, ProxyProfile = _models()
    now = now or timezone.now()
    changed = 0
    for proxy in ProxyProfile._base_manager.all():
        before = ProxyPeriod._base_manager.filter(proxy=proxy, ended_at__isnull=True).values_list("pk", flat=True).first()
        if touch(proxy, now).pk != before:
            changed += 1
    return changed


# ── what may be handed out ───────────────────────────────────────────────────

def blocked_addresses(*, account=None, node=None) -> set[str]:
    """Addresses a lobby or node already used, except the ones this account (or node) used itself."""
    _, ProxyPeriod, _ = _models()
    rows = (ProxyPeriod._base_manager.filter(released=False)
            .filter(Q(account__isnull=False) | Q(node__isnull=False))
            .values_list("address", "account_id", "node_id"))
    blocked = set()
    for address, account_id, node_id in rows:
        if account is not None and account_id == account.pk:
            continue
        if node is not None and account_id is None and node_id == node.pk:
            continue
        blocked.add(address)
    try:                                         # the IP history (N-297): addresses lobbies really left through
        from apps.diplomacy.models import ExitIPRecord

        for ip, account_id in ExitIPRecord._base_manager.values_list("ip", "account_id"):
            if account is None or account_id != account.pk:
                blocked.add(ip)
    except Exception:  # noqa: BLE001 - without the IP history the proxy's own history still holds
        logger.warning("IP history not read for the free pool", exc_info=True)
    return blocked - released_addresses()


def released_addresses() -> set[str]:
    _, ProxyPeriod, _ = _models()
    return set(ProxyPeriod._base_manager.filter(released=True).values_list("address", flat=True)) - set(
        ProxyPeriod._base_manager.filter(released=False).filter(Q(account__isnull=False) | Q(node__isnull=False))
        .values_list("address", flat=True))


def free_pool(organization_id, *, account=None, node=None):
    """Never used, healthy, of this organization, on an address nobody else used; fastest first."""
    _, _, ProxyProfile = _models()
    return ProxyProfile._base_manager.filter(
        organization_id=organization_id, lent_to__isnull=True, owned_since__isnull=True,
        active=True, last_test_status=True, account_reservation__isnull=True, assigned_node__isnull=True,
    ).exclude(address__in=blocked_addresses(account=account, node=node)).order_by("last_test_latency_ms", "address")


def parked_of(*, account=None, node=None, organization_id=None):
    """The owner's own healthy proxies that nobody is using now (they come back before any new one)."""
    _, _, ProxyProfile = _models()
    qs = ProxyProfile._base_manager.filter(active=True, last_test_status=True, account_reservation__isnull=True,
                                           assigned_node__isnull=True)
    if account is not None:
        qs = qs.filter(owner_account=account)
    else:
        qs = qs.filter(owner_node=node, owner_account__isnull=True)
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    return qs.order_by("last_test_latency_ms", "address")


def pick_for_account(account, wanted: int) -> list:
    if wanted <= 0:
        return []
    picked = list(parked_of(account=account, organization_id=account.organization_id).filter(lent_to__isnull=True)[:wanted])
    if len(picked) < wanted:
        picked += list(free_pool(account.organization_id, account=account)[: wanted - len(picked)])
    return picked


def pick_for_node(node):
    return (parked_of(node=node, organization_id=node.organization_id).filter(lent_to__isnull=True).first()
            or free_pool(node.organization_id, node=node).first())


def reserve(account, proxy) -> bool:
    """One reservation, safe against another request taking the same proxy at the same moment."""
    AccountProxyReservation, _, _ = _models()
    try:
        with transaction.atomic():
            AccountProxyReservation._base_manager.create(account=account, proxy_profile=proxy)
        return True
    except IntegrityError:
        return False


def only_its_own(account) -> bool:
    """N-301: the account never falls back to its agent's proxy: another account lives there, and this one has
    (or had) a proxy of its own, or the agent's proxy is another account's."""
    from apps.accounts.models import Account

    AccountProxyReservation, _, ProxyProfile = _models()
    if not account.node_id or not Account._base_manager.filter(node_id=account.node_id, active=True).exclude(pk=account.pk).exists():
        return False
    mine = Q(owner_account=account) | Q(lent_to=account) | Q(account_reservation__account=account)
    others = (Q(owner_account__isnull=False) | Q(lent_to__isnull=False) | Q(account_reservation__isnull=False)) & ~mine
    return (account.platform_proxies or ProxyProfile._base_manager.filter(mine).exists()
            or ProxyProfile._base_manager.filter(others, assigned_node_id=account.node_id).exists())


def release(proxy, now=None) -> bool:
    """'Liberar': a parked proxy is free again (its history stays; its addresses stop blocking)."""
    AccountProxyReservation, ProxyPeriod, ProxyProfile = _models()
    if proxy.assigned_node_id or AccountProxyReservation._base_manager.filter(proxy_profile=proxy).exists():
        return False
    ProxyProfile._base_manager.filter(pk=proxy.pk).update(owner_account=None, owner_node=None, owned_since=None)
    proxy.owner_account_id = proxy.owner_node_id = proxy.owned_since = None
    ProxyPeriod._base_manager.filter(Q(proxy=proxy) | Q(address=proxy.address)).update(released=True)
    touch(proxy, now)
    return True


# ── kept up to date by itself ────────────────────────────────────────────────

def _on_proxy_saved(sender, instance, created, update_fields=None, **kwargs):
    if kwargs.get("raw"):
        return
    if update_fields and set(update_fields) <= TEST_FIELDS | OWNER_FIELDS:
        return                                   # a test run: nothing about its address or its holder
    try:
        touch(instance)
    except Exception:  # noqa: BLE001 - the history never stops a save
        logger.warning("Proxy history not updated for %s", instance.pk, exc_info=True)


def _on_proxy_deleted(sender, instance, **kwargs):
    _, ProxyPeriod, _ = _models()
    ProxyPeriod._base_manager.filter(proxy=instance, ended_at__isnull=True).update(ended_at=timezone.now())


def _on_reservation_changed(sender, instance, **kwargs):
    if kwargs.get("raw"):
        return
    _, _, ProxyProfile = _models()
    origin = kwargs.get("origin")
    if origin is not None and getattr(origin, "model", type(origin)) is ProxyProfile:
        return                                   # the proxy itself is being deleted: its history just closes
    proxy = ProxyProfile._base_manager.filter(pk=instance.proxy_profile_id).first()
    if proxy is None:
        return                                   # deleted together with its proxy
    try:
        touch(proxy)
    except Exception:  # noqa: BLE001
        logger.warning("Proxy history not updated for %s", proxy.pk, exc_info=True)


def connect() -> None:
    AccountProxyReservation, _, ProxyProfile = _models()
    post_save.connect(_on_proxy_saved, sender=ProxyProfile, dispatch_uid="n298_proxy_saved")
    pre_delete.connect(_on_proxy_deleted, sender=ProxyProfile, dispatch_uid="n298_proxy_deleted")
    post_save.connect(_on_reservation_changed, sender=AccountProxyReservation, dispatch_uid="n298_reservation_saved")
    post_delete.connect(_on_reservation_changed, sender=AccountProxyReservation, dispatch_uid="n298_reservation_deleted")


# ── the past (run once after the N-298 deploy) ──────────────────────────────

def import_history(now=None) -> dict:
    """The IP history (N-297) tells which lobby left through which proxy and address, and when: it becomes
    the proxies' past, and a proxy some lobby used becomes that lobby's (the one using it now, else the last
    one). Safe to run again: the import happens once."""
    import re

    from apps.diplomacy.models import ExitIPRecord

    AccountProxyReservation, ProxyPeriod, ProxyProfile = _models()
    now = now or timezone.now()
    counts = {"periods": 0, "owned": 0, "skipped": False}
    proxies = {f"P{p.pk}": p for p in ProxyProfile._base_manager.all()}
    used: dict[int, list] = {}
    if ProxyPeriod._base_manager.filter(source="import").exists():
        counts["skipped"] = True
    else:
        records = (ExitIPRecord._base_manager.exclude(proxy_label="").select_related("account", "node")
                   .order_by("first_seen"))
        for rec in records:
            if not re.fullmatch(r"P\d+", rec.proxy_label or ""):
                continue
            proxy = proxies.get(rec.proxy_label)
            ProxyPeriod._base_manager.create(
                proxy=proxy, proxy_label=rec.proxy_label, organization_id=rec.account.organization_id,
                address=rec.ip, port=int(proxy.port) if proxy else 0, state=ProxyPeriod.RESERVED,
                account=rec.account, account_label=rec.account.label, node=rec.node,
                node_label=getattr(rec.node, "name", "") or "", source="import",
                started_at=rec.first_seen, ended_at=rec.last_seen,
            )
            counts["periods"] += 1
            if proxy is not None:
                used.setdefault(proxy.pk, []).append((rec.first_seen, rec.last_seen, rec.account))
    for proxy in proxies.values():
        if proxy.owned_since is not None:
            continue
        stretches = used.get(proxy.pk, [])
        reservation = AccountProxyReservation._base_manager.filter(proxy_profile=proxy).select_related("account").first()
        changes = {}
        if reservation is not None:
            mine = [first for first, _, account in stretches if account.pk == reservation.account_id]
            changes = {"owner_account_id": reservation.account_id, "owned_since": min(mine + [reservation.created_at])}
        elif stretches:
            last = max(stretches, key=lambda item: item[1])
            changes = {"owner_account_id": last[2].pk, "owned_since": min(first for first, _, _ in stretches)}
        elif proxy.assigned_node_id:
            changes = {"owner_node_id": proxy.assigned_node_id, "owned_since": now}
        if changes:
            ProxyProfile._base_manager.filter(pk=proxy.pk).update(**changes)
            counts["owned"] += 1
    sweep(now)
    return counts
