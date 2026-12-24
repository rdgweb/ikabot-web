"""
Node CRUD views + deploy page.
"""

import json
from collections import Counter

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.http import JsonResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views import View
from django.utils import timezone
from django.views.generic import CreateView, DeleteView, DetailView, ListView, UpdateView

from core.mixins.views import FilterSortListView
from apps.settings_app.utils import get_setting
from ..services.agent_versions import classify_agent_version
from .. import node_drain, windows_agent
from ..models import AgentUpdateRequest, DockerHost, Node
from ..filters import NodeFilter
from ..forms import DockerHostForm, NodeCreateForm, NodeEditForm


class DockerHostListView(LoginRequiredMixin, ListView):
    model = DockerHost
    template_name = "accounts/docker_host_list.html"
    context_object_name = "hosts"


HOST_KEY_SESSION_KEY = "host-key:{pk}"


class DockerHostCreateView(LoginRequiredMixin, CreateView):
    model = DockerHost
    form_class = DockerHostForm
    template_name = "accounts/docker_host_form.html"

    def form_valid(self, form):
        response = super().form_valid(form)
        token = getattr(self.object, "new_enrollment_token", "")
        if token:   # N-106: shown once, on the install page of the next node of this machine
            self.request.session[HOST_KEY_SESSION_KEY.format(pk=self.object.pk)] = token
        return response

    def get_success_url(self):
        return reverse_lazy("accounts:node-create")


class DockerHostTokenRotateView(LoginRequiredMixin, View):
    """POST: a new key for the machine's supervisor; the old one stops working at once (N-106)."""

    def post(self, request, pk):
        if not (request.user.is_staff or request.user.is_superuser):
            raise Http404()
        host = get_object_or_404(DockerHost, pk=pk)
        token = host.issue_enrollment_token()
        host.save(update_fields=["enrollment_token_hash", "enrollment_token", "updated_at"])
        request.session[HOST_KEY_SESSION_KEY.format(pk=host.pk)] = token
        from apps.audit.services import record

        record("dockerhost.updated", target=host, target_label=host.name, details={"campos": ["chave do supervisor"]})
        back = request.POST.get("next", "")
        return redirect(back if back.startswith("/accounts/") else "accounts:docker-host-list")


class DockerHostEditView(LoginRequiredMixin, UpdateView):
    model = DockerHost
    form_class = DockerHostForm
    template_name = "accounts/docker_host_form.html"

    def get_success_url(self):
        return reverse_lazy("accounts:docker-host-list")


def _get_ip_conflicts():
    """Return set of external IPs that appear on more than one active node."""
    ips = (
        Node.objects.filter(active=True)
        .exclude(external_ip="")
        .values_list("external_ip", flat=True)
    )
    counter = Counter(ips)
    return {ip for ip, count in counter.items() if count > 1}



class PlatformNodeGuard:
    """N-131: a platform agent's node is run by the platform — the customer looks, never changes it."""

    def dispatch(self, request, *args, **kwargs):
        pk = kwargs.get("pk")
        if pk and request.user.is_authenticated and not (request.user.is_staff or request.user.is_superuser):
            if Node.objects.filter(pk=pk, platform_managed=True).exists():
                from django.contrib import messages

                messages.error(request, "Este nó é do agente da plataforma: ele é gerenciado em Minha organização > Proxies e agente.")
                return redirect("accounts:node-list")
        return super().dispatch(request, *args, **kwargs)

class PlatformNodeCreateView(LoginRequiredMixin, View):
    """N-207: "Usar o agente da plataforma" — the platform's node first (like a node of one's own), the account is
    registered on it and the agent goes up then. One waiting node per organization is reused."""

    def post(self, request):
        from apps.accounts import platform_agent

        organization = getattr(request, "organization", None)
        if not platform_agent.can_request(request.user, organization):
            raise Http404()
        offer = platform_agent.offer(organization)
        if not offer["offered"] and not request.POST.get("cancel"):
            raise Http404()
        wants_json = "application/json" in request.headers.get("Accept", "")
        if offer["reason"] and not request.POST.get("cancel"):
            if wants_json:
                return JsonResponse({"error": offer["reason"]}, status=400)
            messages.error(request, offer["reason"])
            return redirect("accounts:node-list")
        from django.utils import timezone

        from apps.accounts import platform_reserve
        from apps.audit.services import record

        if request.POST.get("cancel"):
            held = platform_reserve.live(organization=organization)
            if held is not None:
                platform_reserve.end(held, "canceled")
                record("node.platform_released", target=held.node, target_label=held.node.name)
                messages.success(request, "Reserva cancelada.")
            return redirect("accounts:node-list")
        try:
            held = platform_reserve.reserve(organization, request.user)      # N-226: a slot and a proxy wait with the node
        except ValueError as exc:
            if wants_json:
                return JsonResponse({"error": str(exc)}, status=400)
            messages.error(request, str(exc))
            return redirect("accounts:node-list")
        node, until = held.node, f"{timezone.localtime(held.expires_at):%d/%m às %H:%M}"
        record("node.platform_created", target=node, target_label=node.name)
        if wants_json:      # N-318: the account form picks the node without reloading (what was typed stays)
            return JsonResponse({"node": str(node.pk), "name": node.name, "until": until})
        messages.success(request, f"Agente e proxy reservados até {until}: cadastre a conta GameForge neste nó.")
        return redirect(f"{reverse_lazy('accounts:account-create')}?node={node.pk}")


class NodeListView(FilterSortListView):
    model = Node
    filterset_class = NodeFilter
    template_name = "accounts/node_list.html"
    partial_template_name = "accounts/partials/node_table.html"
    paginate_by = 25
    ordering_fields = ["name", "location", "created_at"]
    default_ordering = "name"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["ip_conflicts"] = _get_ip_conflicts()
        from apps.accounts import platform_agent, platform_reserve

        ctx["platform_offer"] = platform_agent.offer_for(self.request.user, getattr(self.request, "organization", None))
        organization = getattr(self.request, "organization", None)
        ctx["platform_held"] = platform_reserve.live(organization=organization) if organization is not None else None
        expected_agent_version = getattr(settings, "EXPECTED_AGENT_VERSION", "").strip()
        for node in ctx["object_list"]:
            node.agent_version_state = classify_agent_version(
                node.agent_version,
                expected_agent_version,
            )
        ctx["expected_agent_version"] = expected_agent_version
        rollout_versions = {
            str(node.agent_version or "").strip()
            for node in ctx["object_list"]
            if node.active and node.is_online and str(node.agent_version or "").strip()
        }
        rollout_images = {
            str(node.agent_image or "").strip()
            for node in ctx["object_list"]
            if node.active and node.is_online and str(node.agent_image or "").strip()
        }
        ctx["mixed_agent_versions"] = len(rollout_versions) > 1
        ctx["mixed_agent_images"] = len(rollout_images) > 1
        return ctx


class NodeDetailView(LoginRequiredMixin, DetailView):
    model = Node
    template_name = "accounts/node_detail.html"
    context_object_name = "node"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["accounts"] = self.object.accounts.all()
        ctx["expected_agent_version"] = getattr(settings, "EXPECTED_AGENT_VERSION", "").strip()
        ctx["agent_version_state"] = classify_agent_version(
            self.object.agent_version,
            ctx["expected_agent_version"],
        )

        # Proxy profile
        try:
            ctx["proxy_profile"] = self.object.proxy_profile
        except Exception:
            ctx["proxy_profile"] = None

        # IP conflict detection
        node = self.object
        if node.external_ip:
            conflict_nodes = (
                Node.objects.filter(external_ip=node.external_ip, active=True)
                .exclude(pk=node.pk)
            )
            ctx["ip_conflict_nodes"] = list(conflict_nodes)
        else:
            ctx["ip_conflict_nodes"] = []

        if windows_agent.is_windows(node):
            ctx["windows"] = {**windows_agent.status_of(node), "can_change": _may_manage(self.request, node)}

        # Fila Celery/Redis deste no (tasks presas no broker)
        try:
            from apps.jobs.services.agent_queue import node_queue_stats
            ctx["queue_stats"] = node_queue_stats(str(node.pk))
        except Exception:
            ctx["queue_stats"] = None

        return ctx


class NodeQueuePurgeView(PlatformNodeGuard, LoginRequiredMixin, View):
    """POST: limpa a fila Celery/Redis (imediata + unacked) de um no."""

    def post(self, request, pk):
        from django.contrib import messages
        from django.shortcuts import redirect
        from apps.jobs.services.agent_queue import purge_node
        node = get_object_or_404(Node, pk=pk)
        try:
            res = purge_node(str(node.pk))
            messages.success(
                request,
                f"Fila limpa: {res['queue_len']} imediata(s) + {res['unacked']} reservada(s). "
                f"Reinicie o worker deste nó para soltar o que ele tem em memória.",
            )
        except Exception as exc:
            messages.error(request, f"Falha ao limpar fila: {exc}")
        return redirect("accounts:node-detail", pk=node.pk)


NEW_TOKEN_SESSION_KEY = "agent-key:{pk}"


def _may_manage(request, node) -> bool:
    """Platform staff, or an owner/operator of the node's organization (N-106)."""
    if request.user.is_staff or request.user.is_superuser:
        return True
    if node.transport != Node.TRANSPORT_HTTPS:
        return False                                   # a broker node shows the platform's Redis
    from apps.orgs.views import can_change

    return can_change(request)


def install_commands(*, hub_url: str, node, token: str, image: str) -> tuple[str, str]:
    """docker run for Linux/macOS and for Windows PowerShell: only the hub address and the node key."""
    name = f"ikahub-agente-{str(node.pk)[:8]}"
    agent_name = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in node.name)[:40] or name
    pairs = [("HUB_URL", hub_url), ("AGENT_NODE_ID", str(node.pk)), ("AGENT_TOKEN", token),
             ("AGENT_TRANSPORT", "https"), ("AGENT_NAME", agent_name)]
    # N-221: "--pull always" — without it docker reuses a "latest" the machine already had (a tester got 0.1.53)
    linux =[f"docker run -d --pull always --restart unless-stopped --name {name}"] + [f"  -e {key}={value}" for key, value in pairs] + [f"  {image}"]
    windows = [f"docker run -d --pull always --restart unless-stopped --name {name}"] + [f'  -e "{key}={value}"' for key, value in pairs] + [f"  {image}"]
    return " \\\n".join(linux), " `\n".join(windows)


def _keep_new_token_for_one_view(request, node) -> None:
    """N-106: the key is shown once, on the next page, and then only its hash exists."""
    token = getattr(node, "new_agent_token", "")
    if token:
        request.session[NEW_TOKEN_SESSION_KEY.format(pk=node.pk)] = token


def _without_platform_fields(request, form):
    """N-126: the Docker host (the platform's supervisor) is not a customer's choice."""
    if not (request.user.is_staff or request.user.is_superuser):
        form.fields.pop("docker_host", None)
    return form


class NodeCreateView(LoginRequiredMixin, CreateView):
    model = Node
    form_class = NodeCreateForm
    template_name = "accounts/node_create.html"

    def get_form(self, form_class=None):
        return _without_platform_fields(self.request, super().get_form(form_class))

    def form_valid(self, form):
        form.instance.transport = Node.TRANSPORT_HTTPS     # N-106: a new agent never touches the broker
        response = super().form_valid(form)
        _keep_new_token_for_one_view(self.request, self.object)
        return response

    def get_success_url(self):
        return reverse_lazy("accounts:node-deploy", kwargs={"pk": self.object.pk})


class NodeTokenRotateView(PlatformNodeGuard, LoginRequiredMixin, View):
    """POST: a new key for the node's agent; the old one stops working at once (N-106)."""

    def post(self, request, pk):
        node = get_object_or_404(Node, pk=pk)        # scoped: only a node of the person's organization
        if not _may_manage(request, node):
            raise Http404()
        node.new_agent_token = node.issue_agent_token()
        node.save(update_fields=["agent_token_hash", "deploy_token", "updated_at"])
        _keep_new_token_for_one_view(request, node)
        from apps.audit.services import record

        record("node.updated", target=node, target_label=node.name, details={"campos": ["chave do agente"]})
        return redirect("accounts:node-deploy", pk=node.pk)


class NodeEditView(PlatformNodeGuard, LoginRequiredMixin, UpdateView):
    model = Node
    form_class = NodeEditForm
    template_name = "accounts/node_edit.html"

    def get_form(self, form_class=None):
        return _without_platform_fields(self.request, super().get_form(form_class))

    def get_success_url(self):
        return reverse_lazy("accounts:node-detail", kwargs={"pk": self.object.pk})


class NodeDeleteView(PlatformNodeGuard, LoginRequiredMixin, DeleteView):
    model = Node
    success_url = reverse_lazy("accounts:node-list")
    template_name = "accounts/node_confirm_delete.html"


class NodeToggleView(PlatformNodeGuard, LoginRequiredMixin, View):
    """POST: toggle active status of a node/agent. Returns HTMX toast."""

    def post(self, request, pk):
        node = get_object_or_404(Node, pk=pk)
        node.active = not node.active
        node.save(update_fields=["active"])

        status_label = "ativado" if node.active else "desativado"
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Agent {node.name} {status_label}.",
            },
            "nodeToggled": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class NodeProxyTestView(LoginRequiredMixin, View):
    """POST: test the proxy assigned to this node. Returns HTMX inline result."""

    def post(self, request, pk):
        node = get_object_or_404(Node, pk=pk)

        try:
            proxy_profile = node.proxy_profile
        except Exception:
            proxy_profile = None

        if not proxy_profile:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs mt-3" style="background: #fde8e5;">'
                '<i class="bi bi-x-circle-fill" style="color: var(--ik-bad);"></i>'
                '<span>Nenhum proxy atribuído a este nó.</span>'
                '</div>'
            )
            return HttpResponse(html)

        from apps.proxy.services import test_proxy
        result = test_proxy(proxy_profile)

        if result["success"]:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs mt-3" style="background: #e8f2e0;">'
                '<i class="bi bi-check-circle-fill" style="color: var(--ik-good);"></i>'
                f'<span>Proxy OK — IP de saída: <strong class="font-mono">{result["ip"]}</strong> '
                f'({result["latency_ms"]}ms)</span>'
                '</div>'
            )
        else:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs mt-3" style="background: #fde8e5;">'
                '<i class="bi bi-x-circle-fill" style="color: var(--ik-bad);"></i>'
                f'<span>Falha: {result["error"]}</span>'
                '</div>'
            )
        return HttpResponse(html)


class NodeDeployView(PlatformNodeGuard, LoginRequiredMixin, DetailView):
    """Shows deploy token + docker command after node creation."""
    model = Node
    template_name = "accounts/node_deploy.html"
    context_object_name = "node"

    def get(self, request, *args, **kwargs):
        node = self.get_object()
        if node.transport == Node.TRANSPORT_HTTPS:
            return self._install_page(request, node)
        # N-106: a broker node's page shows the platform's Redis address and password: staff only
        if not (request.user.is_staff or request.user.is_superuser):
            raise Http404()
        return super().get(request, *args, **kwargs)

    def _install_page(self, request, node):
        """N-106: the customer's install page — one command, the hub address and the node key, no Redis."""
        from django.shortcuts import render

        new_token = request.session.pop(NEW_TOKEN_SESSION_KEY.format(pk=node.pk), "")
        hub_url = (getattr(settings, "HUB_PUBLIC_URL", "") or get_setting("agent_deploy_hub_url", "").strip()
                   or f"{request.scheme}://{request.get_host()}").rstrip("/")
        image = get_setting("agent_deploy_image", "").strip() or "blackoneal/ikabot-web-agent:latest"
        linux, windows = install_commands(hub_url=hub_url, node=node, token=new_token or "<CHAVE-DO-NO>", image=image)
        program = windows_agent.release()
        return render(request, "accounts/node_install.html", {
            "program": program, "link_code": windows_agent.link_code(hub_url, node, new_token) if new_token else "",
            "tab": "windows" if program.version else "linux",
            "node": node, "new_token": new_token, "linux_command": linux, "windows_command": windows,
            "can_change": _may_manage(request, node),
        })

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        # the key exists in clear text only right after it was issued, once
        new_token = self.request.session.pop(NEW_TOKEN_SESSION_KEY.format(pk=self.object.pk), "")
        ctx["new_token"] = new_token
        token_shown = new_token or "<CHAVE-DO-NO>"
        # Build the hub URL for the deploy command
        request = self.request
        default_hub_url = f"{request.scheme}://{request.get_host()}"
        hub_url = get_setting("agent_deploy_hub_url", "").strip() or default_hub_url
        redis_url = get_setting("agent_deploy_redis_url", "").strip() or getattr(settings, "REDIS_URL", "") or "redis://redis:6379/0"
        agent_image = get_setting("agent_deploy_image", "").strip() or "blackoneal/ikabot-web-agent:latest"
        supervisor_image = get_setting("supervisor_deploy_image", "").strip() or "blackoneal/ikabot-web-supervisor:v0.6.0"
        ctx["hub_url"] = hub_url
        ctx["redis_url"] = redis_url
        ctx["agent_image"] = agent_image
        ctx["supervisor_image"] = supervisor_image
        agent_container_name = f"ikabot-agent-{str(self.object.pk)[:8]}"
        command_lines = [
            f"docker run -d --pull always --restart unless-stopped --name {agent_container_name}",
            f"  -e HUB_URL={hub_url}",
            f"  -e REDIS_URL={redis_url}",
            f"  -e AGENT_TOKEN={token_shown}",
            f"  -e AGENT_NODE_ID={self.object.pk}",
            f"  -e AGENT_IMAGE={agent_image}",
            f"  {agent_image}",
        ]
        ctx["deploy_command"] = (
            f"docker run -d --pull always --restart unless-stopped --name {agent_container_name} \\\n"
            f"  -e HUB_URL={hub_url} \\\n"
            f"  -e REDIS_URL={redis_url} \\\n"
            f"  -e AGENT_TOKEN={token_shown} \\\n"
            f"  -e AGENT_NODE_ID={self.object.pk} \\\n"
            f"  -e AGENT_IMAGE={agent_image} \\\n"
            f"  {agent_image}"
        )
        ctx["deploy_command_windows"] = " `\n".join(command_lines)
        ctx["compose_update_command"] = (
            "docker compose pull <servico-do-agent> && "
            "docker compose up -d --no-deps <servico-do-agent>"
        )
        host = self.object.docker_host
        ctx["docker_host"] = host
        if host:
            new_host_token = self.request.session.pop(HOST_KEY_SESSION_KEY.format(pk=host.pk), "")
            ctx["new_host_token"] = new_host_token
            host_token_shown = new_host_token or "<CHAVE-DA-MAQUINA>"
            ctx["supervisor_command"] = (
                "docker inspect ikabot-host-supervisor >/dev/null 2>&1 || docker run -d --pull always \\\n"
                "  --name ikabot-host-supervisor --restart unless-stopped \\\n"
                "  --read-only --cap-drop ALL --security-opt no-new-privileges:true \\\n"
                "  --pids-limit 100 --memory 192m --cpus 0.50 --tmpfs /tmp:rw,noexec,nosuid,size=16m \\\n"
                "  -v /var/run/docker.sock:/var/run/docker.sock \\\n"
                f"  -e HUB_URL={hub_url} \\\n"
                f"  -e IKABOT_HOST_ID={host.pk} \\\n"
                f"  -e IKABOT_HOST_TOKEN={host_token_shown} \\\n"
                f"  -e SUPERVISOR_IMAGE={supervisor_image} \\\n"
                f"  {supervisor_image}"
            )
            ctx["deploy_command"] = (
                ctx["deploy_command"].replace(
                    f"  {agent_image}",
                    f"  --label com.ikabot.managed=true \\\n"
                    f"  --label com.ikabot.host-id={host.pk} \\\n"
                    f"  --label com.ikabot.node-id={self.object.pk} \\\n"
                    f"  --label com.ikabot.component=agent \\\n"
                    f"  {agent_image}",
                )
            )
            ctx["first_install_command"] = f"{ctx['supervisor_command']}\n\n{ctx['deploy_command']}"
        else:
            ctx["supervisor_command"] = ""
            ctx["first_install_command"] = ctx["deploy_command"]
        return ctx


class NodeCancelUpdateView(PlatformNodeGuard, LoginRequiredMixin, View):
    """N-261: give up a queued update — the node goes back to taking jobs."""

    def post(self, request, pk):
        node = get_object_or_404(Node, pk=pk, active=True)
        cancelled = AgentUpdateRequest.objects.filter(node=node, status="queued").update(
            status="cancelled", finished_at=timezone.now(), updated_at=timezone.now(),
            status_message="Cancelada antes de ser aplicada.")
        if cancelled:
            messages.success(request, f"Atualização de {node.name} cancelada; o nó voltou a pegar jobs.")
        else:
            messages.info(request, "Não havia atualização na fila para este nó.")
        if windows_agent.is_windows(node):
            return redirect("accounts:node-detail", pk=node.pk)
        return redirect("notes:changelog")


class NodeRequestUpdateView(PlatformNodeGuard, LoginRequiredMixin, View):
    """Queue a versioned update for one node's scoped updater."""

    def post(self, request, pk):
        from apps.notes.services import get_registry_release

        node = get_object_or_404(Node, pk=pk, active=True)
        if windows_agent.is_windows(node):
            if not _may_manage(request, node):
                raise Http404()
            refused = windows_agent.request_update(node, request.user)
            if refused:
                messages.error(request, refused)
            else:
                messages.success(request, f"Atualização de {node.name} pedida: o programa aplica assim que terminar o que está fazendo.")
            return redirect("accounts:node-detail", pk=node.pk)
        release = get_registry_release("agent", force=True)
        if release.error or not release.version:
            messages.error(request, release.error or "Não foi possível determinar a versão publicada.")
        elif not node.is_online:
            messages.error(request, "O agente precisa estar online para receber a atualização.")
        elif not node.docker_host:
            messages.error(request, "Vincule o agente a um Host Docker antes de atualizar.")
        elif not node.supervisor_is_online:
            messages.error(request, "Instale ou reconecte o supervisor deste nó antes de atualizar.")
        elif node.agent_version == release.version:
            messages.info(request, f"{node.name} ja esta na versao {release.version}.")
        else:
            with transaction.atomic():
                Node.objects.select_for_update().get(pk=node.pk)
                active_update = AgentUpdateRequest.objects.filter(
                    node=node, status__in=["queued", "running"]
                ).exists()
                if active_update:
                    messages.warning(request, "Já existe uma atualização pendente para este nó.")
                else:
                    if not release.digest.startswith("sha256:"):
                        messages.error(request, "A versão publicada não possui digest verificável.")
                        return redirect("notes:changelog")
                    AgentUpdateRequest.objects.create(
                        node=node,
                        requested_by=request.user,
                        target_version=release.version,
                        target_image=f"{release.repository}@{release.digest}",
                    )
                    # N-261: never refused for being busy — the node stops taking new jobs and updates when free
                    busy = node_drain.busy_jobs(node)
                    messages.success(request, (
                        f"Atualização de {node.name} para v{release.version} na fila: "
                        + (f"o nó não pega jobs novos e atualiza assim que {busy} job(s) em andamento terminarem."
                           if busy else "o nó está livre e atualiza em instantes.")))
        return redirect("notes:changelog")
