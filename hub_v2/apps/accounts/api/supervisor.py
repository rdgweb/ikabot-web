"""Outbound-only API used by one Docker host supervisor."""

import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import node_drain
from apps.accounts.models import AgentUpdateRequest, DockerHost


def _authenticated_host(request):
    host_id = request.META.get("HTTP_X_IKABOT_HOST_ID", "").strip()
    token = request.META.get("HTTP_X_IKABOT_HOST_TOKEN", "").strip()
    if not host_id or not token:
        return None
    try:
        host = DockerHost._base_manager.select_related("organization").get(pk=host_id, active=True)
    except (DockerHost.DoesNotExist, ValueError, ValidationError):
        return None
    if not host.enrollment_token_matches(token):
        return None
    # N-106: a supervisor only reaches its machine's organization (the scope middleware resets it)
    from apps.orgs import scope

    scope.activate(host.organization, deny=host.organization is None)
    return host


class SupervisorHeartbeatView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        host = _authenticated_host(request)
        if not host:
            return Response({"error": "Invalid host credentials."}, status=status.HTTP_403_FORBIDDEN)
        machine_id = str(request.data.get("machine_id") or "").strip()
        if not machine_id:
            return Response({"error": "machine_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if host.machine_id and not secrets.compare_digest(host.machine_id, machine_id):
            return Response({"error": "Docker engine identity mismatch."}, status=status.HTTP_409_CONFLICT)
        # every machine of the platform, not only this organization's: one engine, one enrollment
        duplicate = DockerHost._base_manager.exclude(pk=host.pk).filter(machine_id=machine_id).exists()
        if duplicate:
            return Response({"error": "Docker engine already enrolled."}, status=status.HTTP_409_CONFLICT)
        host.machine_id = machine_id
        host.supervisor_version = str(request.data.get("version") or "")[:64]
        host.supervisor_image = str(request.data.get("image") or "")[:255]
        host.last_seen_at = timezone.now()
        host.save(update_fields=["machine_id", "supervisor_version", "supervisor_image", "last_seen_at", "updated_at"])
        from apps.accounts.host_capacity import collection_due, record_sample
        record_sample(host, request.data.get("capacity"), host.last_seen_at)
        nodes = list(host.nodes.filter(active=True).values_list("pk", flat=True))
        return Response({
            "ok": True,
            "host_id": str(host.pk),
            "collect_capacity": collection_due(host, host.last_seen_at, components=request.data.get("capacity_format") == 2),
            "capacity_compose_project": "ikabot-web" if str(host.pk) == str(settings.PLATFORM_AGENT_HOST_ID) else "",
            "managed_node_ids": [str(value) for value in nodes],
        })


class SupervisorUpdateNextView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        host = _authenticated_host(request)
        if not host:
            return Response({"error": "Invalid host credentials."}, status=status.HTTP_403_FORBIDDEN)
        host.last_seen_at = timezone.now()
        host.save(update_fields=["last_seen_at", "updated_at"])
        with transaction.atomic():
            candidates = list(
                AgentUpdateRequest._base_manager.select_for_update()
                .select_related("node")
                .filter(node__docker_host=host, node__active=True, status="queued")
                .exclude(node__agent_image="windows-exe")          # N-228: that one updates itself
                .order_by("created_at")[:10]
            )
            update = next(
                # N-261: queued jobs wait for the new version; only work in progress holds the update back
                (item for item in candidates if node_drain.pending_update(item.node) is not None
                 and node_drain.busy_jobs(item.node) == 0),
                None,
            )
            if update:
                update.status = "running"
                update.started_at = timezone.now()
                update.status_message = "Solicitacao recebida pelo supervisor do host."
                update.save(update_fields=["status", "started_at", "status_message", "updated_at"])
        if not update:
            return Response({"update": None})
        return Response({"update": {
            "id": str(update.pk),
            "node_id": str(update.node_id),
            "target_version": update.target_version,
            "target_image": update.target_image,
        }})


class SupervisorUpdateStatusView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, update_id):
        host = _authenticated_host(request)
        if not host:
            return Response({"error": "Invalid host credentials."}, status=status.HTTP_403_FORBIDDEN)
        next_status = str(request.data.get("status") or "")
        if next_status not in {"running", "succeeded", "failed"}:
            return Response({"error": "Invalid status."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            update = AgentUpdateRequest._base_manager.get(pk=update_id, node__docker_host=host)
        except AgentUpdateRequest.DoesNotExist:
            return Response({"error": "Update request not found."}, status=status.HTTP_404_NOT_FOUND)
        if update.status in {"succeeded", "failed"} and next_status in {"succeeded", "failed"}:
            # the agent already closed it by reporting the new version (rollout.settle): the late answer is fine
            return Response({"ok": True, "status": update.status})
        allowed = {"queued": {"running", "failed"}, "running": {"running", "succeeded", "failed"}}
        if next_status not in allowed.get(update.status, set()):
            return Response({"error": "Invalid status transition."}, status=status.HTTP_409_CONFLICT)
        update.status = next_status
        update.status_message = str(request.data.get("message") or "")[:4000]
        if next_status in {"succeeded", "failed"}:
            update.finished_at = timezone.now()
        update.save(update_fields=["status", "status_message", "finished_at", "updated_at"])
        return Response({"ok": True})


class SupervisorProvisionNextView(APIView):
    """N-131: the next platform agent to create or remove on this machine (only the platform's machine has any)."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        from apps.accounts.platform_agent import next_request

        host = _authenticated_host(request)
        if not host:
            return Response({"error": "Invalid host credentials."}, status=status.HTTP_403_FORBIDDEN)
        try:
            payload = next_request(host)
        except RuntimeError as exc:
            return Response({"provision": None, "error": str(exc)})
        return Response({"provision": payload})


class SupervisorProvisionStatusView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, request_id):
        from apps.accounts.platform_agent import finish_request

        host = _authenticated_host(request)
        if not host:
            return Response({"error": "Invalid host credentials."}, status=status.HTTP_403_FORBIDDEN)
        if not finish_request(host, request_id, str(request.data.get("status") or ""), str(request.data.get("message") or "")):
            return Response({"error": "Provision request not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"ok": True})
