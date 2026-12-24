"""N-260: which machine of the platform a new agent goes to.

A machine may take agents while it is reachable, not in maintenance, under its own limit and with measured room
(RAM, CPU, disk). The one with the most room is chosen; a machine without a fresh measurement comes last, by its limit
alone. Agents already running never move.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings
from django.db.models import Q
from django.utils import timezone


@dataclass
class Room:
    machine: object
    limit: int
    taken: int
    free: int
    measured: bool
    why: str            # what limits it, or why it takes none


def machines() -> list:
    """The machines that host the platform's agents: the configured one and the ones given a limit."""
    from .models import DockerHost

    wanted = Q(platform_limit__isnull=False)
    if settings.PLATFORM_AGENT_HOST_ID:
        wanted |= Q(pk=settings.PLATFORM_AGENT_HOST_ID)
    return list(DockerHost._base_manager.filter(wanted, active=True).order_by("created_at", "pk"))


def limit_of(machine) -> int:
    return machine.platform_limit if machine.platform_limit is not None else settings.PLATFORM_AGENT_LIMIT


def _taken_ids(machine=None) -> set:
    """Nodes that hold a slot: running or on the way, being removed (until Docker confirms) and reserved ones."""
    from .models import AgentProvisionRequest, Node, PlatformReservation

    nodes = Node._base_manager.filter(platform_managed=True, docker_host__isnull=False, active=True)
    # node_ref survives organization/node deletion; the nullable FK does not.
    removing = AgentProvisionRequest._base_manager.filter(action="remove", status__in=["queued", "running", "failed"])
    held = PlatformReservation._base_manager.filter(ended_at__isnull=True, expires_at__gt=timezone.now(),
                                                    node__docker_host__isnull=True, joins__isnull=True)
    if machine is not None:
        nodes, removing, held = (found.filter(docker_host=machine) for found in (nodes, removing, held))
    return (set(nodes.values_list("pk", flat=True)) | set(removing.order_by().values_list("node_ref", flat=True))
            | set(held.values_list("node_id", flat=True)))


def taken(machine=None) -> int:
    return len(_taken_ids(machine))


def room_of(machine, now=None) -> Room:
    from apps.orgs.host_estimate import estimate

    now = now or timezone.now()
    limit, used = limit_of(machine), taken(machine)
    configured = max(0, limit - used)
    if not machine.is_online:
        return Room(machine, limit, used, 0, False, "fora do ar")
    if machine.platform_drain:
        return Room(machine, limit, used, 0, False, "em manutenção")
    measured = estimate(machine, now, configured)
    if "reason" in measured:
        return Room(machine, limit, used, configured, False, "limite configurado, sem medição atual")
    free = measured["configured"]
    return Room(machine, limit, used, free, True, "limite configurado" if measured["physical"] >= configured else measured["limiting"])


def rooms(now=None) -> list[Room]:
    return [room_of(machine, now) for machine in machines()]


def choose(now=None, *, avoid=()) -> tuple[object | None, str]:
    """(machine, why). `avoid`: machines where this agent already failed, taken only when nothing else fits."""
    found = rooms(now)
    avoid = set(avoid)
    options = sorted((room for room in found if room.free > 0),
                     key=lambda room: (room.machine.pk in avoid, not room.measured, -room.free, room.taken,
                                       room.machine.created_at, str(room.machine.pk)))
    told = "; ".join(f"{room.machine.name}: {room.free} de {room.limit} ({room.why})" for room in found)
    if not options:
        return None, f"Nenhuma máquina com vaga. {told}"[:300]
    return options[0].machine, f"{options[0].machine.name}. {told}"[:300]


def lock() -> None:
    """Every choice and reservation goes one at a time (call inside a transaction)."""
    from .models import DockerHost

    pks = [machine.pk for machine in machines()]
    list(DockerHost._base_manager.select_for_update().filter(pk__in=pks).order_by("pk").values_list("pk", flat=True))
