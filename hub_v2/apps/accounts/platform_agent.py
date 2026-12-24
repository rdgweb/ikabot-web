"""Platform agent add-on (N-131): the platform runs the agent of one customer's GameForge account.

A node of the customer's organization, on the platform's machine, created and removed by the platform's
supervisor. The account moves to that node while the add-on is on and back to its previous node after.
It never reaches the game from the server's own IP: the container requires a proxy, and switching on
requires the account to have proxies.
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing.plans import ACCOUNTS_PER_AGENT

logger = logging.getLogger(__name__)

FULL = "As vagas de agente da plataforma estão esgotadas no momento."
CHARACTERS_PER_AGENT = 24             # N-301: past this many active characters one more account prefers a new agent
SHARES_SINCE = (0, 16, 4)             # the agent that never uses the proxy of another account
TRIES = 3          # N-260: times a container is tried before someone has to look


def host():
    """The platform's machine, when configured and its supervisor is alive."""
    from .models import DockerHost

    if not settings.PLATFORM_AGENT_HOST_ID:
        return None
    return DockerHost._base_manager.filter(pk=settings.PLATFORM_AGENT_HOST_ID, active=True).first()


def running_count() -> int:
    """Slots taken in every machine: until removal is confirmed, orphaned agents and live reservations included."""
    from .platform_hosts import taken

    return taken()


def slots_left() -> int:
    from .platform_hosts import rooms

    return sum(room.free for room in rooms())


def shared_agent(organization, account=None):
    """N-301: the agent this organization already has and where one more account fits, the least busy one (None: a new
    agent). Every account keeps leaving through its own proxies."""
    found = _with_seats(organization, account)
    if not found:
        return None
    node = min(found, key=lambda item: item.characters)
    return node if node.characters < CHARACTERS_PER_AGENT or slots_left() < 1 else None


def seats_left(organization) -> int:
    """How many more accounts fit in the agents this organization already has."""
    return sum(ACCOUNTS_PER_AGENT - node.used for node in _with_seats(organization))


def _with_seats(organization, account=None) -> list:
    from django.db.models import Count, Q

    from apps.orgs.services import DEFAULT_SLUG

    from .models import GameAccount, Node
    from .services.agent_versions import parse_version

    if organization is None or organization.slug == DEFAULT_SLUG:        # the platform's own accounts: one agent each
        return []
    nodes = Node._base_manager.filter(organization=organization, platform_managed=True, active=True, docker_host__isnull=False)
    if account is not None:
        nodes = nodes.exclude(pk=account.node_id)
    found = []
    for node in (nodes.annotate(used=Count("accounts", filter=Q(accounts__platform_agent=True)))
                 .filter(used__gt=0, used__lt=ACCOUNTS_PER_AGENT).select_related("docker_host").order_by("created_at")):
        # one that is still going up has no version yet: it will come with the current one
        if not node.agent_version or (parse_version(node.agent_version) or (0,)) >= SHARES_SINCE:
            node.characters = GameAccount._base_manager.filter(account__platform_agent_node=node, active=True).count()
            found.append(node)
    return found


def has_proxies(account) -> bool:
    from apps.proxy.models import AccountProxyReservation

    return AccountProxyReservation._base_manager.filter(
        account=account, proxy_profile__active=True, proxy_profile__last_test_status=True).exists()


def why_not(account) -> str:
    """Why switching on is not possible now ('' when it is)."""
    from apps.billing.quotas import platform_refusal

    from .platform_hosts import rooms
    from .platform_reserve import live

    found = rooms()
    if not found:
        return "O agente da plataforma ainda não está disponível."
    if not any(room.machine.is_online for room in found):
        return "A máquina da plataforma está fora do ar no momento. Tente mais tarde."
    if not account.platform_agent:
        if (live(node=account.node) is None and not any(room.free > 0 for room in found)
                and shared_agent(account.organization, account) is None):
            return FULL
        refusal = platform_refusal(account.organization, account)
        if refusal:
            return refusal
    if not account.platform_proxies and not has_proxies(account):
        return "Ligue os proxies da plataforma (ou cadastre os seus) antes: o agente da plataforma nunca sai pelo IP do servidor."
    return ""


def _image() -> str:
    from apps.notes.services import get_registry_release

    release = get_registry_release("agent")
    if release.error or not release.digest.startswith("sha256:"):
        raise RuntimeError("A versão publicada do agente não tem digest verificável.")
    return f"{release.repository}@{release.digest}"


WAITING_NAME = "Agente da plataforma"


def offer(organization) -> dict:
    """N-207: may this organization take the platform's agent now? {'offered', 'free', 'reason'} for the pages."""
    from apps.billing.services import account_for, free_addons, subscribed
    from apps.orgs.services import DEFAULT_SLUG

    from .platform_hosts import machines

    if organization is None or organization.slug == DEFAULT_SLUG or not machines():
        return {"offered": False, "free": False, "reason": ""}
    billing = account_for(organization)
    free = free_addons(billing)[0]
    reason = "" if (free or subscribed(billing)) else "Os adicionais precisam de uma assinatura ativa."
    return {"offered": True, "free": free, "reason": reason}


def can_request(user, organization) -> bool:
    """N-318: who may ask for the platform's agent for an organization: its owner or operator, or the platform admin
    working in it (who can already register the account there)."""
    if organization is None or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser:
        return True
    from apps.orgs.models import Membership
    from apps.orgs.services import role_of

    return role_of(user, organization) in (Membership.OWNER, Membership.OPERATOR)


def offer_for(user, organization) -> dict:
    """N-318: the offer as the page shows it: not offered to someone who can't ask for it (the button gave 404)."""
    result = dict(offer(organization))
    if result["offered"] and not can_request(user, organization):
        result["offered"] = False
    return result


def is_waiting(node) -> bool:
    """N-207: a platform node made before its account — no machine yet, the agent comes when the account arrives."""
    return bool(node is not None and node.platform_managed and node.docker_host_id is None)


def waiting_node(organization):
    """The organization's platform node waiting for an account (made when there is none): the customer picks it like
    any node when registering the account, and the agent goes up on it."""
    from .models import Node

    found = (Node._base_manager.filter(organization=organization, platform_managed=True, docker_host__isnull=True, active=True)
             .filter(accounts__isnull=True).order_by("created_at").first())
    if found is not None:
        return found
    taken = set(Node._base_manager.filter(organization=organization).values_list("name", flat=True))
    name = WAITING_NAME
    n = 2
    while name in taken:
        name, n = f"{WAITING_NAME} {n}", n + 1
    return Node._base_manager.create(name=name, organization=organization, transport=Node.TRANSPORT_HTTPS, platform_managed=True,
                                     description="Esperando a conta: cadastre a conta GameForge neste nó")


def provision(account, *, internal=False) -> None:
    """Create the node (or take the platform node the account was registered on), move the account onto it and ask
    the supervisor for the container."""
    from core.encryption import encrypt

    from . import platform_hosts, platform_reserve
    from .models import Account, AgentProvisionRequest, Node

    if not platform_hosts.machines():
        raise RuntimeError('O agente da plataforma ainda nao esta disponivel.')
    with transaction.atomic():
        # The machines' lock serializes capacity reservations; the account lock makes retries idempotent.
        platform_hosts.lock()
        locked = Account._base_manager.select_for_update().get(pk=account.pk)
        if locked.platform_agent:
            validate_account_node(locked)
            account.refresh_from_db()
            return
        if Account._base_manager.filter(organization_id=locked.organization_id,
                                        email__iexact=locked.email, platform_agent=True).exclude(pk=locked.pk).exists():
            raise RuntimeError('Este lobby ja possui um agente da plataforma nesta organizacao.')
        reason = why_not(locked)
        if reason:
            raise RuntimeError(reason)
        if internal:
            from django.db.models import Q
            from apps.jobs.models import Job
            from apps.orgs.services import DEFAULT_SLUG
            if locked.organization.slug != DEFAULT_SLUG:
                raise RuntimeError("A implantação interna é exclusiva da organização Principal.")
            if not locked.active:
                raise RuntimeError("Ative o lobby antes de implantar o agente.")
            if Job._base_manager.filter(account=locked).filter(
                Q(status__in=["queued", "scheduled", "running"]) | Q(lease_expires_at__gt=timezone.now())
            ).exists():
                raise RuntimeError("O lobby tem trabalhos pendentes ou em execução. Aguarde antes de implantar.")
            _image()
        account.refresh_from_db()
        shared = None if internal else shared_agent(account.organization, account)
        if shared is not None:
            _join(account, shared)
            return
        held = platform_reserve.live(node=account.node)
        machine, why = None, ""
        if held is not None and held.docker_host is not None and held.docker_host.is_online and not held.docker_host.platform_drain:
            machine, why = held.docker_host, f"Reserva de {timezone.localtime(held.created_at):%d/%m %H:%M}. {held.choice}"[:300]
        if machine is None:
            machine, why = platform_hosts.choose()
        if machine is None:
            raise RuntimeError(FULL)
        if is_waiting(account.node):
            node = account.node
            node.docker_host = machine
            node.description = f"Agente da plataforma para {account.label}"
            token = node.issue_agent_token()
            node.save(update_fields=["docker_host", "description", "agent_token_hash", "deploy_token", "updated_at"])
        else:
            name = f'plataforma-{account.pk.hex[:8]}'
            suffix = 2
            while Node._base_manager.filter(organization_id=account.organization_id, name=name).exists():
                name = f'plataforma-{account.pk.hex[:8]}-{suffix}'
                suffix += 1
            node = Node._base_manager.create(
                name=name, organization_id=account.organization_id,
                transport=Node.TRANSPORT_HTTPS, platform_managed=True, docker_host=machine,
                description=f"Agente da plataforma para {account.label}",
            )
            token = node.new_agent_token
        AgentProvisionRequest._base_manager.create(docker_host=machine, node=node, node_ref=node.pk, action="create",
                                                   token_enc=encrypt(token), choice=why)
        account.previous_node = account.node if account.node_id and not account.node.platform_managed else account.previous_node
        account.node = node
        account.platform_agent_node = node
        account.platform_agent, account.platform_agent_ends_at = True, None
        account.save(update_fields=["previous_node", "node", "platform_agent_node", "platform_agent",
                                    "platform_agent_ends_at", "updated_at"])
        if internal:
            _point_node_to_proxy(account, node)
            from apps.proxy.models import ProxyProfile
            if not node.proxy or not ProxyProfile._base_manager.filter(
                assigned_node=node, account_reservation__account=account,
                active=True, last_test_status=True,
            ).exists():
                raise RuntimeError("Reserve um proxy saudável e livre para este lobby antes de implantar.")
    if not internal:
        _point_node_to_proxy(account, node)
    platform_reserve.use(node)


def _join(account, node) -> None:
    """The account goes to the agent already running: nothing is created, its proxies stay only its own."""
    from apps.proxy.models import ProxyProfile

    from . import platform_reserve
    from .models import Node

    before = account.node
    if before is not None and before.platform_managed:
        ProxyProfile._base_manager.filter(assigned_node=before, account_reservation__account=account).update(assigned_node=None)
        platform_reserve.use(before)
    elif before is not None:
        account.previous_node = before
    account.node = account.platform_agent_node = node
    account.platform_agent, account.platform_agent_ends_at = True, None
    account.save(update_fields=["previous_node", "node", "platform_agent_node", "platform_agent", "platform_agent_ends_at", "updated_at"])
    if is_waiting(before) and not before.accounts.exists():
        Node._base_manager.filter(pk=before.pk).update(active=False, proxy="", description="Conta no agente que já existia")
    Node._base_manager.filter(pk=node.pk).update(description="Agente da plataforma para " + ", ".join(
        node.accounts.order_by("label").values_list("label", flat=True))[:200])


def validate_account_node(account, *, lock=False):
    """A platform node belongs to one organization's account (or the few that share it, all with the add-on on)."""
    from django.core.exceptions import ValidationError
    from django.db.models import Q
    from .models import Account, Node

    if account.platform_agent and (not account.platform_agent_node_id or account.node_id != account.platform_agent_node_id):
        raise ValidationError({'node': 'O agente da plataforma deve coincidir com o no da conta. Desative o adicional antes de trocar o no.'})
    if not account.node_id:
        return
    nodes = Node._base_manager
    if lock:
        nodes = nodes.select_for_update()
    node = nodes.get(pk=account.node_id)
    if not node.platform_managed:
        return
    if account.organization_id != node.organization_id:
        raise ValidationError({'node': 'O agente pertence a outra organizacao.'})
    others = Account._base_manager.filter(Q(node=node) | Q(platform_agent_node=node)).exclude(pk=account.pk)
    if others.exists() and not (account.platform_agent and others.count() < ACCOUNTS_PER_AGENT
                                and not others.filter(platform_agent=False).exists()):
        raise ValidationError({'node': 'Este agente da plataforma ja pertence a outra conta.'})
    if account._state.adding and node.docker_host_id and not account.platform_agent:
        raise ValidationError({'node': 'Crie um novo no de plataforma para cadastrar esta conta.'})


def _queue_removal(node, machine_id) -> None:
    """Ask once for the container to go; a container created again after the last removal needs a new one."""
    from .models import AgentProvisionRequest

    requests = AgentProvisionRequest._base_manager.filter(node_ref=node.pk)
    last = requests.filter(action='remove').order_by('-created_at').first()
    created = requests.filter(action='create').order_by('-created_at').first()
    if last is None or (created is not None and created.created_at > last.created_at):
        AgentProvisionRequest._base_manager.create(docker_host_id=machine_id, node=node, node_ref=node.pk, action='remove')
    elif last.status == 'failed':
        last.status, last.message = 'queued', ''
        last.save(update_fields=['status', 'message', 'updated_at'])


def retire_node(node, *, excluding_account=None):
    """Queue an idempotent removal, retaining the node/history and capacity until confirmation."""
    from django.core.exceptions import ValidationError
    from django.db.models import Q
    from apps.jobs.models import Job
    from apps.proxy.models import ProxyProfile
    from .models import Account, AgentProvisionRequest, Node

    with transaction.atomic():
        node = Node._base_manager.select_for_update().get(pk=node.pk)
        if not node.platform_managed:
            return
        users = Account._base_manager.filter(Q(node=node) | Q(platform_agent_node=node))
        if excluding_account is not None:
            users = users.exclude(pk=excluding_account.pk)
        if users.exists():
            raise ValidationError('O agente ainda esta vinculado a outra conta; concilie os vinculos antes de remover.')
        if Job._base_manager.filter(node=node).filter(
            Q(status__in=['queued', 'running']) | Q(lease_expires_at__gt=timezone.now())
        ).exists():
            raise ValidationError('Aguarde os jobs e reservas de execucao deste agente terminarem antes de remover.')
        AgentProvisionRequest._base_manager.filter(node_ref=node.pk, action='create', status='queued').update(
            status='failed', message='Conta removida antes do provisionamento.', token_enc='', finished_at=timezone.now())
        ProxyProfile._base_manager.filter(assigned_node=node).update(assigned_node=None)
        node.active, node.proxy = False, ''
        node.save(update_fields=['active', 'proxy', 'updated_at'])
        if node.docker_host_id:
            _queue_removal(node, node.docker_host_id)


def deleting_account(account):
    """All deletion paths (including queryset/admin deletion) retire this account's platform nodes."""
    from .models import Node
    ids = {account.node_id, account.platform_agent_node_id} - {None}
    for node in Node._base_manager.filter(pk__in=ids, platform_managed=True).order_by('pk'):
        if _goes_on_without(account, node):
            continue
        retire_node(node, excluding_account=account)


def _goes_on_without(account, node) -> bool:
    """N-301: another account still uses this agent: it stays, now with a proxy of whoever stays."""
    from apps.proxy.models import ProxyProfile

    from .models import Account

    other = Account._base_manager.filter(platform_agent_node=node, platform_agent=True).exclude(pk=account.pk).first()
    if other is None:
        return False
    if ProxyProfile._base_manager.filter(assigned_node=node, account_reservation__account=account).update(assigned_node=None):
        node.proxy = ""
        node.save(update_fields=["proxy", "updated_at"])
        _point_node_to_proxy(other, node)
    return True


def _point_node_to_proxy(account, node) -> None:
    from apps.proxy.models import ProxyProfile

    current = ProxyProfile._base_manager.filter(assigned_node=node).first()
    if current is not None:                       # N-207: the node the account was registered on already uses one
        if node.proxy != current.proxy_url:
            node.proxy = current.proxy_url
            node.save(update_fields=["proxy"])
        return
    proxy = ProxyProfile._base_manager.filter(
        account_reservation__account=account, active=True, last_test_status=True, assigned_node__isnull=True).first()
    if proxy is None:                              # N-327: the new node is the demand for one more (up to 3)
        from apps.proxy.services import attach_one

        attach_one(account)
        if ProxyProfile._base_manager.filter(assigned_node=node).exists():   # lending already pointed the node at it
            node.refresh_from_db(fields=["proxy"])
            return
        proxy = ProxyProfile._base_manager.filter(
            account_reservation__account=account, active=True, last_test_status=True, assigned_node__isnull=True).first()
        if proxy is None:
            return
    proxy.assigned_node = node
    proxy.save(update_fields=["assigned_node"])
    node.proxy = proxy.proxy_url
    node.save(update_fields=["proxy"])


def end(account) -> None:
    """Remove the container, move the account back and leave the platform node inactive."""
    from apps.proxy.models import ProxyProfile

    from .models import Account

    with transaction.atomic():
        Account._base_manager.select_for_update().get(pk=account.pk)
        account.refresh_from_db()
        if not account.platform_agent and not account.platform_agent_node_id:
            return
        node = account.platform_agent_node
        stays = node is not None and _goes_on_without(account, node)
        if node is not None and not stays:
            from django.db.models import Q
            if Account._base_manager.filter(Q(node=node) | Q(platform_agent_node=node)).exclude(pk=account.pk).exists():
                raise RuntimeError('O agente ainda esta vinculado a outra conta. Concilie os vinculos antes de desativar.')
            ProxyProfile._base_manager.filter(assigned_node=node).update(assigned_node=None)
            node.active = False
            node.proxy = ""
            node.save(update_fields=["active", "proxy", "updated_at"])
            machine = node.docker_host or host()
            if machine is not None:
                _queue_removal(node, machine.pk)
        previous = account.previous_node
        if previous is not None and previous.active:
            account.node = previous                        # without one, it stays on the switched-off platform node
        elif stays:                                        # ... or on a switched-off one, never on the agent it no longer has
            from .models import Node

            account.node = Node._base_manager.create(name=f"sem-agente-{account.pk.hex[:8]}-{timezone.now():%d%H%M%S}", active=False,
                                                     organization=account.organization, transport=Node.TRANSPORT_HTTPS,
                                                     platform_managed=True, description=f"{account.label} sem agente")
        account.platform_agent, account.platform_agent_ends_at, account.platform_agent_billed = False, None, False
        account.platform_agent_node = None
        account.platform_agent_payment_id, account.platform_agent_payment_url = "", ""
        account.save(update_fields=["node", "platform_agent", "platform_agent_ends_at", "platform_agent_billed",
                                    "platform_agent_node", "platform_agent_payment_id", "platform_agent_payment_url", "updated_at"])


def accounts_with_agent(organization) -> int:
    """Agents the next monthly charge includes (on, or switched off before ever being charged)."""
    from django.db.models import Q

    from .models import Account

    return Account._base_manager.filter(organization=organization, platform_agent=True).filter(
        Q(platform_agent_ends_at__isnull=True) | Q(platform_agent_billed=False)).count()


def mark_billed(organization) -> int:
    from .models import Account

    return Account._base_manager.filter(organization=organization, platform_agent=True,
                                        platform_agent_billed=False).update(platform_agent_billed=True)


def end_due(organization=None, now=None, *, include_held: bool = True) -> int:
    """Switched off and over, or the plan no longer allows work: the container goes away."""
    from apps.billing.services import state_for

    from .models import Account

    now = now or timezone.now()
    agents = Account._base_manager.filter(platform_agent=True).select_related("organization", "platform_agent_node", "previous_node")
    if organization is not None:
        agents = agents.filter(organization=organization)
    held, ended = {}, 0
    for account in agents:
        if account.organization_id not in held:
            held[account.organization_id] = include_held and not state_for(account.organization, now).allows_work
        if (account.platform_agent_ends_at and account.platform_agent_ends_at <= now) or held[account.organization_id]:
            end(account)
            ended += 1
    return ended


def schedule_all_off(organization, until) -> int:
    from django.db.models import Q

    from .models import Account

    return Account._base_manager.filter(organization=organization, platform_agent=True).filter(
        Q(platform_agent_ends_at__isnull=True) | Q(platform_agent_ends_at__gt=until)).update(platform_agent_ends_at=until)


def next_request(machine):
    """The supervisor's next work order (the key in clear text leaves once and is erased)."""
    from core.encryption import decrypt

    from .models import AgentProvisionRequest

    with transaction.atomic():
        from core.auth.agent_policy import operation_state
        candidates = (AgentProvisionRequest._base_manager.select_for_update().select_related("node__organization")
                      .filter(docker_host=machine, status="queued").order_by("created_at"))
        # An expired tenant must not receive a new platform agent or block
        # another tenant's provisioning/removal behind it in the queue.
        job = next((item for item in candidates if item.action != "create" or item.node is None
                    or operation_state(item.node)["operation_allowed"]), None)
        if job is None:
            return None
        payload = {"id": str(job.pk), "action": job.action, "node_id": str(job.node_ref)}
        if job.action == "create":
            node = job.node
            if node is None or not node.active or not job.token_enc:
                job.status, job.message, job.finished_at = "failed", "Nó removido antes de o agente nascer.", timezone.now()
                job.save(update_fields=["status", "message", "finished_at", "updated_at"])
                return None
            hub_url = (settings.SITE_URL or settings.HUB_PUBLIC_URL).rstrip("/")
            payload.update({
                "container_name": f"ikahub-plat-{node.pk.hex[:12]}",
                "image": _image(),
                "memory_bytes": settings.PLATFORM_AGENT_MEMORY_MB * 1024 * 1024,
                "nano_cpus": 500_000_000,
                "environment": {
                    "HUB_URL": hub_url, "AGENT_NODE_ID": str(node.pk), "AGENT_TOKEN": decrypt(job.token_enc),
                    "AGENT_TRANSPORT": "https", "AGENT_NAME": node.name, "AGENT_REQUIRE_PROXY": "1",
                },
            })
            job.token_enc = ""                              # handed over once; the hub keeps only the hash
        job.status = "running"
        job.save(update_fields=["status", "token_enc", "updated_at"])
    return payload


def finish_request(machine, request_id, status: str, message: str) -> bool:
    from .models import AgentProvisionRequest

    job = AgentProvisionRequest._base_manager.filter(pk=request_id, docker_host=machine, status="running").first()
    if job is None or status not in ("succeeded", "failed"):
        return False
    job.status, job.message, job.finished_at = status, (message or "")[:2000], timezone.now()
    job.save(update_fields=["status", "message", "finished_at", "updated_at"])
    if status == "failed":
        logger.warning("Platform agent %s for node %s failed: %s", job.action, job.node_ref, job.message[:200])
    try:
        if job.action == "create" and status == "failed" and job.node is not None and job.node.active:
            _queue_removal(job.node, machine.pk)       # whatever was left behind goes; then it is tried again
        elif job.action == "remove" and status == "succeeded" and job.node is not None and job.node.active:
            create_again(job.node, first_only=True)
    except Exception:  # noqa: BLE001 - the answer to the supervisor stands; the maintenance run tries again
        logger.exception("Platform agent of node %s could not be tried again", job.node_ref)
    from apps.notifications import admin

    admin.agent(job)
    return True


def create_again(node, *, first_only: bool = False) -> bool:
    """N-260: the container failed and its remains are gone: the slot is free, and the agent is asked again, on another
    machine when there is one. The first time at once, then in the maintenance run, up to TRIES."""
    from core.encryption import encrypt

    from . import platform_hosts
    from .models import Account, AgentProvisionRequest, Node

    with transaction.atomic():
        platform_hosts.lock()
        node = Node._base_manager.select_for_update().get(pk=node.pk)
        requests = AgentProvisionRequest._base_manager.filter(node_ref=node.pk)
        last = requests.order_by("-created_at").first()
        failed = requests.filter(action="create", status="failed")
        if (not node.active or last is None or last.action != "remove" or last.status != "succeeded" or not failed.exists()
                or not Account._base_manager.filter(platform_agent_node=node, platform_agent=True).exists()):
            return False
        if node.docker_host_id is not None:
            node.docker_host = None                    # its slot is free for whoever comes first
            node.save(update_fields=["docker_host", "updated_at"])
        if failed.count() >= (2 if first_only else TRIES):
            return False
        machine, why = platform_hosts.choose(avoid=failed.values_list("docker_host_id", flat=True))
        if machine is None:
            return False
        node.docker_host = machine
        token = node.issue_agent_token()
        node.save(update_fields=["docker_host", "agent_token_hash", "deploy_token", "updated_at"])
        AgentProvisionRequest._base_manager.create(docker_host=machine, node=node, node_ref=node.pk, action="create",
                                                   token_enc=encrypt(token), choice=f"Nova tentativa. {why}"[:300])
    return True


def retry_failed() -> int:
    """Every account whose platform agent has no container yet because creating it failed."""
    from .models import Account

    waiting = Account._base_manager.filter(platform_agent=True, platform_agent_node__active=True,
                                           platform_agent_node__docker_host__isnull=True).select_related("platform_agent_node")
    return sum(create_again(account.platform_agent_node) for account in waiting)
