"""Conservative planning estimate for the currently configured provisioning host."""
from datetime import timedelta
from math import floor

from django.conf import settings

from apps.accounts.models import AgentProvisionRequest, PlatformHostSample, PlatformReservation

GIB = 1024**3
DISK_PER_AGENT = GIB // 4            # measured in December 2026: 4 MB written, plus up to 30 MB of logs
CPU_PER_AGENT = 0.5
MIN_SAMPLES = 80


def estimate(host, now, configured_slots):
    if not host.is_online:
        return {"reason": "Supervisor desconectado."}
    samples = list(PlatformHostSample._base_manager.filter(
        host=host, recorded_at__gte=now - timedelta(hours=24),
    ).order_by("-recorded_at"))
    if not samples or samples[0].recorded_at < now - timedelta(minutes=30):
        return {"reason": "Aguardando uma leitura atual do host."}
    started = list(AgentProvisionRequest._base_manager.filter(
        docker_host=host, action="create", status="succeeded", finished_at__gte=now - timedelta(hours=24),
    ).values_list("finished_at", flat=True))
    limits = []
    for sample in samples:
        reading = sample.ikahub.get("headroom", {})
        if not {"available_memory_bytes", "load_15m", "disk_total_bytes", "disk_free_bytes"} <= reading.keys():
            continue
        ram_reserve = max(GIB // 2, sample.memory_bytes // 5)
        disk_reserve = max(5 * GIB, reading["disk_total_bytes"] // 10)
        later = sum(1 for moment in started if moment > sample.recorded_at)      # not in this reading yet
        limits.append({
            "RAM": (reading["available_memory_bytes"] - ram_reserve) // (settings.PLATFORM_AGENT_MEMORY_MB * 1024**2) - later,
            "CPU": floor((sample.cpu_count * 0.75 - reading["load_15m"]) / CPU_PER_AGENT) - later,
            "Disco": (reading["disk_free_bytes"] - disk_reserve) // DISK_PER_AGENT - later,
        })
    if not samples[0].ikahub.get("headroom", {}).get("disk_total_bytes"):
        return {"reason": "Aguardando a medição do disco Docker verificado neste host."}
    if len(limits) < MIN_SAMPLES:
        return {"reason": f"Histórico de 24 h em formação ({len(limits)} de {MIN_SAMPLES} leituras válidas)."}
    pending = AgentProvisionRequest._base_manager.filter(
        docker_host=host, action="create", status__in=["queued", "running"],
    ).values("node_ref").distinct().count() + PlatformReservation._base_manager.filter(
        docker_host=host, ended_at__isnull=True, expires_at__gt=now, node__docker_host__isnull=True, joins__isnull=True,
    ).count()
    resources = {name: max(0, min(sample[name] for sample in limits) - pending) for name in limits[0]}
    physical = min(resources.values())
    return {
        "physical": physical,
        "limiting": ", ".join(name for name, count in resources.items() if count == physical),
        "configured": min(physical, configured_slots),
    }
