"""Agent update eligibility and queueing shared by the administrative actions."""
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.orgs.services import DEFAULT_SLUG

from .models import AgentUpdateRequest, Node
from .services.agent_versions import classify_agent_version


def centrally_managed_nodes():
    return Node._base_manager.filter(Q(platform_managed=True) | Q(organization__slug=DEFAULT_SLUG))


def eligible(node, release):
    return (
        not release.error
        and bool(release.digest.startswith("sha256:"))
        and node.active
        and node.is_online
        and node.supervisor_is_online
        and node.agent_image != "windows-exe"                # N-228: the Windows program has its own release
        and classify_agent_version(node.agent_version, release.version).code == "outdated"
    )


STALE_RUNNING = timedelta(minutes=30)


def settle(node):
    """An update the supervisor took but never answered must not hold the next ones back forever: it is done when
    the agent itself reports the version it asked for, and given up after half an hour without that."""
    now = timezone.now()
    open_requests = AgentUpdateRequest._base_manager.filter(node=node, status__in=["queued", "running"])
    reached = open_requests.filter(target_version=node.agent_version) if node.agent_version else open_requests.none()
    done = reached.update(status="succeeded", finished_at=now, updated_at=now,
                          status_message=f"Confirmado pelo agente: versão {node.agent_version} em execução.")
    stale = open_requests.filter(status="running", started_at__lt=now - STALE_RUNNING).update(
        status="failed", finished_at=now, updated_at=now,
        status_message="Sem confirmação do supervisor em 30 minutos; liberado para um novo pedido.")
    return done, stale


def enqueue(nodes, release, actor):
    """Lock each node and revalidate. Repeated or overlapping requests remain safe."""
    count = 0
    for node_id in nodes.order_by("pk").values_list("pk", flat=True).iterator():
        with transaction.atomic():
            node = nodes.select_for_update().filter(pk=node_id).first()
            if node is None or not eligible(node, release):
                continue
            settle(node)
            if AgentUpdateRequest._base_manager.filter(node=node, status__in=["queued", "running"]).exists():
                continue
            AgentUpdateRequest._base_manager.create(
                node=node, requested_by=actor, target_version=release.version,
                target_image=f"{release.repository}@{release.digest}",
            )
            count += 1
    return count
