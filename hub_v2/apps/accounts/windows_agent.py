"""N-228: the agent as a Windows program — which release there is, the code that links a computer to a node and the
updates asked for on the hub. The program is published on GitHub by .github/workflows/windows-agent.yml."""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from . import node_drain
from .models import AgentUpdateRequest, Node
from .rollout import settle
from .services.agent_versions import classify_agent_version, parse_version

IMAGE = "windows-exe"                  # what the program reports as its image
REPOSITORY, TAG, FILE = "rdgweb/ikabot-web", "agent-windows-v", "IkaHubAgente.exe"
KEY, FRESH, FAILED, KEPT = "windows-agent:release", 600, 60, 7 * 86400


@dataclass(frozen=True)
class WindowsRelease:
    version: str = ""
    url: str = ""
    sha256: str = ""
    megabytes: int = 0


def _newest(payload) -> WindowsRelease:
    found = []
    for item in payload:
        version = str(item.get("tag_name") or "").removeprefix(TAG)
        if item.get("draft") or not str(item.get("tag_name") or "").startswith(TAG) or parse_version(version) is None:
            continue
        for asset in item.get("assets") or []:
            digest = str(asset.get("digest") or "")
            url = f"https://github.com/{REPOSITORY}/releases/download/{TAG}{version}/{FILE}"
            if asset.get("name") == FILE and digest.startswith("sha256:") and asset.get("browser_download_url") == url:
                found.append((parse_version(version), WindowsRelease(version, url, digest[7:], round(asset.get("size", 0) / 1e6))))
    return max(found, key=lambda row: row[0])[1] if found else WindowsRelease()


def release() -> WindowsRelease:
    """The newest published program; the last one known while GitHub does not answer; empty when there is none."""
    if not getattr(settings, "WINDOWS_AGENT_RELEASES", True):
        return WindowsRelease()
    known = cache.get(KEY)
    if isinstance(known, WindowsRelease):
        return known
    try:
        response = requests.get(f"https://api.github.com/repos/{REPOSITORY}/releases", params={"per_page": 50},
                                headers={"Accept": "application/vnd.github+json"}, timeout=6)
        response.raise_for_status()
        found = _newest(response.json())
    except (requests.RequestException, ValueError, TypeError, AttributeError):
        found = cache.get(KEY + ":last") or WindowsRelease()
        cache.set(KEY, found, FAILED)
        return found
    cache.set(KEY, found, FRESH)
    if found.version:
        cache.set(KEY + ":last", found, KEPT)
    return found


def is_windows(node) -> bool:
    return node.agent_image == IMAGE


def link_code(hub_url: str, node, token: str) -> str:
    """What the person pastes in the program: the hub, the node and its key, in one line."""
    raw = json.dumps({"h": hub_url, "n": str(node.pk), "k": token, "a": node.name[:60]}, separators=(",", ":"))
    return "IKA1-" + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def status_of(node) -> dict:
    """What the node's page shows about its program."""
    found = release()
    last = AgentUpdateRequest._base_manager.filter(node=node).order_by("-created_at").first()
    return {"release": found, "outdated": classify_agent_version(node.agent_version, found.version).code == "outdated",
            "last": last, "waiting": bool(last and last.status in ("queued", "running"))}


def request_update(node, user) -> str:
    """Asks the program to update itself. Returns why it cannot be asked ("" when it was)."""
    found = release()
    if not found.version:
        return "Não foi possível consultar a versão publicada agora. Tente de novo em alguns minutos."
    if classify_agent_version(node.agent_version, found.version).code != "outdated":
        return f"{node.name} já está na versão {node.agent_version}."
    if not node.updater_is_online:
        return "O computador deste agente precisa estar ligado e conectado para atualizar."
    with transaction.atomic():
        Node._base_manager.select_for_update().get(pk=node.pk)
        settle(node)
        if AgentUpdateRequest._base_manager.filter(node=node, status__in=["queued", "running"]).exists():
            return "Já existe uma atualização pendente para este nó."
        AgentUpdateRequest._base_manager.create(node=node, requested_by=user, target_version=found.version,
                                                target_image=f"{found.url}#sha256={found.sha256}")
    return ""


def next_update(node, version: str) -> dict | None:
    """The program asks every half minute: this is also how the hub knows that the computer is there."""
    Node._base_manager.filter(pk=node.pk).update(updater_last_seen_at=timezone.now(), updater_version=version[:64])
    with transaction.atomic():
        Node._base_manager.select_for_update().get(pk=node.pk)
        update = node_drain.pending_update(node)
        if update is None or not update.target_image.startswith("https://github.com/") or node_drain.busy_jobs(node):
            return None
        update.status, update.started_at = "running", timezone.now()
        update.status_message = "O programa recebeu o pedido e está baixando a versão."
        update.save(update_fields=["status", "started_at", "status_message", "updated_at"])
    url, _, digest = update.target_image.partition("#sha256=")
    return {"id": str(update.pk), "version": update.target_version, "url": url, "sha256": digest}


def finish(node, pk: str, status: str, message: str) -> bool:
    """The answer of the program. A late one, about a request already closed, changes nothing."""
    if status not in ("succeeded", "failed"):
        return False
    now = timezone.now()
    return bool(AgentUpdateRequest._base_manager.filter(pk=pk, node=node, status="running").update(
        status=status, status_message=message[:500], finished_at=now, updated_at=now))
