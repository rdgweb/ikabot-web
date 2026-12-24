"""Administrative inventory. Configured limits are distinct from host capacity."""
from django.db.models import Q
from django.utils import timezone

from apps.accounts import platform_agent, platform_hosts
from apps.accounts.models import AgentProvisionRequest, DockerHost, PlatformHostSample, PlatformReservation
from apps.accounts.host_capacity import enabled
from apps.proxy import platform as proxies
from apps.proxy.models import ProxyProfile
from apps.settings_app import maintenance

from .models import Invite
from .services import DEFAULT_SLUG


def _bars(sample) -> list[dict]:
    """How full the machine is, in the last reading."""
    from django.template.defaultfilters import filesizeformat

    reading = sample.ikahub.get("headroom") or {}
    bars = []
    if reading.get("available_memory_bytes") is not None and sample.memory_bytes:
        free = reading["available_memory_bytes"]
        bars.append({"name": "RAM", "used": round(100 - free * 100 / sample.memory_bytes), "text": f"{filesizeformat(free)} livres"})
    if reading.get("load_15m") is not None and sample.cpu_count:
        bars.append({"name": "CPU", "used": min(100, round(reading["load_15m"] * 100 / sample.cpu_count)),
                     "text": f"carga {reading['load_15m']:.1f} de {sample.cpu_count}".replace(".", ",")})
    if reading.get("disk_total_bytes"):
        free = reading["disk_free_bytes"]
        bars.append({"name": "Disco", "used": round(100 - free * 100 / reading["disk_total_bytes"]), "text": f"{filesizeformat(free)} livres"})
    return bars


def money_overview(rows) -> dict:
    """N-260: what came in this month, what comes in each month and who is late."""
    from apps.billing import plans
    from apps.billing.ledger import charges
    from apps.billing.services import monthly_value, subscribed

    month = timezone.localdate().replace(day=1)
    every = charges(None, None)
    paid = [row for row in every if row["state"] == "paid" and timezone.localdate(row["paid_at"]) >= month]
    paying = [row["billing"] for row in rows if subscribed(row["billing"])]
    return {
        "received": plans.brl(sum(row["value"] or 0 for row in paid)), "received_note": f"{len(paid)} pagamento{'s' if len(paid) != 1 else ''}",
        "monthly": plans.brl(sum(monthly_value(account) for account in paying)), "monthly_note": f"{len(paying)} assinatura{'s' if len(paying) != 1 else ''}",
        "overdue": sum(1 for row in every if row["state"] == "overdue"),
        "trials": sum(1 for row in rows if row["state"].code == "trial"), "charges": every[:12],
    }


def capacity_overview():
    now = timezone.now()
    inventory = ProxyProfile._base_manager.filter(
        Q(organization__slug=DEFAULT_SLUG) | Q(lent_to__isnull=False)
    )
    free = proxies.platform_free().count()
    agent_count = platform_agent.running_count()
    rooms = {room.machine.pk: room for room in platform_hosts.rooms(now)}
    slots = sum(room.free for room in rooms.values())
    limit = sum(room.limit for room in rooms.values())
    host = platform_agent.host()
    hosts = []
    for machine in DockerHost._base_manager.filter(active=True).select_related("organization").order_by("name"):
        collecting = enabled(machine)
        samples = list(PlatformHostSample._base_manager.filter(host=machine).order_by("-recorded_at")[:8]) if collecting else []
        hosts.append({
            "host": machine, "collecting": collecting, "platform": host == machine, "samples": samples,
            "room": rooms.get(machine.pk), "bars": _bars(samples[0]) if samples else [],
        })
        room = rooms.get(machine.pk)
        hosts[-1]["pips"] = [i < room.taken for i in range(min(40, max(room.limit, room.taken)))] if room else []
    packages = max(0, free - proxies.PLATFORM_RESERVE) // proxies.PROXIES_PER_ACCOUNT
    return {
        "hosts": hosts,
        "others": [item for item in hosts if item["room"] is None],
        "measured_at": now,
        "agent_limit": limit,
        "agent_note": f"{agent_count} de {limit} em uso",
        "proxy_note": f"{proxies.PLATFORM_RESERVE} guardados",
        "held": PlatformReservation._base_manager.filter(ended_at__isnull=True, expires_at__gt=now)
        .select_related("organization", "docker_host"),
        "choices": AgentProvisionRequest._base_manager.select_related("node__organization", "docker_host").order_by("-created_at")[:8],
        "agent_allocated": agent_count,
        "agent_slots": slots,
        "proxy_total": inventory.count(),
        "proxy_reserved": inventory.filter(account_reservation__isnull=False).count(),
        "proxy_free": free,
        "proxy_packages": packages,
        "proxy_package_size": proxies.PROXIES_PER_ACCOUNT,
        "proxy_reserve": proxies.PLATFORM_RESERVE,
        "beta_invites": Invite.objects.filter(
            role="", used_at__isnull=True, expires_at__gt=now
        ).count(),
        "disk": maintenance.disk(),
        "database": maintenance.database()["size"],
    }
