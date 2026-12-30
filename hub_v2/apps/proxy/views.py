"""
Views para o app Proxy — CRUD, sincronização e teste de proxies.
"""

import json

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views import View
from django.views.generic import CreateView, TemplateView, UpdateView
from .forms import ProxyForm
from .models import ProxyProfile


# ── Helpers ─────────────────────────────────────────────────────────────────

def _htmx_toast(message: str, kind: str = "success") -> str:
    return json.dumps({"toast": {"type": kind, "message": message}})


# ── List ─────────────────────────────────────────────────────────────────────

class ProxyListView(LoginRequiredMixin, TemplateView):
    """N-298: every proxy of every organization (the platform's page): who owns it, where it is, what it was."""
    template_name = "proxy/proxy_list.html"

    def get_context_data(self, **kwargs):
        from .board import TABS, board_context

        ctx = super().get_context_data(**kwargs)
        tab = self.request.GET.get("tab", "all")
        full = self.request.GET.get("full") == "1" and self.request.user.is_superuser
        ctx.update(board_context(
            tab=tab if tab in dict(TABS) else "all", org=self.request.GET.get("org", "")[:40],
            lobby=self.request.GET.get("lobby", "")[:40], full=full, world=self.request.GET.get("world", "")[:20],
            people=self.request.GET.get("people", "") if self.request.GET.get("people") in ("on", "off") else "",
        ))
        ctx["can_see_full"] = self.request.user.is_superuser
        return ctx


class ProxyTableView(LoginRequiredMixin, View):
    """GET /proxy/table/ — the list lives on one page now."""

    def get(self, request):
        return redirect("proxy:list")


class ProxyReleaseView(LoginRequiredMixin, View):
    """POST /proxy/<pk>/release/ — N-298: a parked platform proxy becomes free again (only by hand)."""

    def post(self, request, pk):
        from apps.audit.services import record

        from .ownership import release

        proxy = get_object_or_404(ProxyProfile, pk=pk, lent_to__isnull=True)
        owner = proxy.owner_account.label if proxy.owner_account_id else (proxy.owner_node.name if proxy.owner_node_id else "")
        if release(proxy):
            record("proxyprofile.updated", target=proxy, target_label=f"P{proxy.pk} liberado (era de {owner or 'ninguém'})")
            message, kind = f"P{proxy.pk} liberado: pode ir para outro lobby.", "success"
        else:
            message, kind = f"P{proxy.pk} está em uso e não pode ser liberado.", "error"
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": kind, "message": message}, "proxyTableRefresh": True})
        return resp


class ProxyReplaceNowView(LoginRequiredMixin, View):
    """POST /proxy/<pk>/replace/ — a parked proxy replaced now, from the replacements kept for manual use."""

    def post(self, request, pk):
        from apps.audit.services import record

        from .replacement import replace_now

        proxy = get_object_or_404(ProxyProfile, pk=pk)
        ok, message = replace_now(proxy)
        if ok:
            record("proxyprofile.updated", target=proxy, target_label=f"P{proxy.pk} trocado à mão")
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success" if ok else "error", "message": message}, "proxyTableRefresh": True})
        if ok:
            resp["HX-Refresh"] = "true"
        return resp


# ── CRUD ─────────────────────────────────────────────────────────────────────

class ProxyCreateView(LoginRequiredMixin, CreateView):
    model = ProxyProfile
    form_class = ProxyForm
    template_name = "proxy/proxy_form.html"
    success_url = reverse_lazy("proxy:list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["form_title"] = "Novo Proxy"
        ctx["form_subtitle"] = "Cadastrar proxy manual ou externo"
        return ctx


class ProxyEditView(LoginRequiredMixin, UpdateView):
    model = ProxyProfile
    form_class = ProxyForm
    template_name = "proxy/proxy_form.html"
    success_url = reverse_lazy("proxy:list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["form_title"] = "Editar Proxy"
        ctx["form_subtitle"] = f"{self.object.address}:{self.object.port}"
        return ctx


class ProxyDeleteView(LoginRequiredMixin, View):
    """POST: delete proxy. Clears Node.proxy if assigned."""

    def post(self, request, pk):
        proxy = get_object_or_404(ProxyProfile, pk=pk)
        node = proxy.assigned_node
        if node:
            node.proxy = ""
            node.save(update_fields=["proxy"])
        label = f"{proxy.address}:{proxy.port}"
        proxy.delete()

        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": f"Proxy {label} excluído."},
                                         "proxyTableRefresh": True})
        return resp


class ProxyToggleView(LoginRequiredMixin, View):
    """POST: toggle active status of a proxy."""

    def post(self, request, pk):
        proxy = get_object_or_404(ProxyProfile, pk=pk)
        proxy.active = not proxy.active
        proxy.save(update_fields=["active"])

        label = "ativado" if proxy.active else "desativado"
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({
            "toast": {"type": "success", "message": f"Proxy {proxy.address}:{proxy.port} {label}."},
            "proxyTableRefresh": True,
        })
        return resp


# ── Test single ───────────────────────────────────────────────────────────────

class ProxyTestView(LoginRequiredMixin, View):
    """POST /proxy/<pk>/test/ — tests one proxy; the page reloads its list."""

    def post(self, request, pk):
        from .services import test_proxy

        proxy = get_object_or_404(ProxyProfile, pk=pk)
        result = test_proxy(proxy)
        if result["success"]:
            toast_msg, toast_type = f"P{proxy.pk} ok ({result['latency_ms']} ms)", "success"
        else:
            toast_msg, toast_type = f"P{proxy.pk} falhou: {result['error'][:120]}", "error"
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": toast_type, "message": toast_msg}, "proxyTableRefresh": True})
        return resp


# ── Test all ──────────────────────────────────────────────────────────────────

class ProxyTestAllView(LoginRequiredMixin, View):
    """POST /proxy/test-all/ — tests all active proxies in parallel."""

    def post(self, request):
        from .services import test_all_proxies

        result = test_all_proxies(auto_inactivate=True, auto_reassign=True)

        parts = [f"{result['ok']}/{result['tested']} OK"]
        if result["failed"]:
            parts.append(f"{result['failed']} falhas")
        if result["inactivated"]:
            parts.append(f"{result['inactivated']} inativados")
        if result["reassigned"]:
            parts.append(f"{result['reassigned']} nós reatribuídos")

        kind = "success" if result["failed"] == 0 else ("warning" if result["ok"] > 0 else "error")
        msg = "Teste concluído — " + ", ".join(parts) + "."

        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({
            "toast": {"type": kind, "message": msg},
            "proxyTableRefresh": True,
        })
        return resp


# ── Bulk delete ───────────────────────────────────────────────────────────────

class ProxyBulkDeleteView(LoginRequiredMixin, View):
    """POST /proxy/bulk-delete/ — delete multiple proxies at once."""

    def post(self, request):
        proxy_ids = request.POST.getlist("proxy_ids")
        if not proxy_ids:
            resp = HttpResponse(status=204)
            resp["HX-Trigger"] = _htmx_toast("Nenhum proxy selecionado.", "warning")
            return resp

        proxies = ProxyProfile.objects.filter(pk__in=proxy_ids).select_related("assigned_node")
        count = proxies.count()

        for proxy in proxies:
            if proxy.assigned_node:
                proxy.assigned_node.proxy = ""
                proxy.assigned_node.save(update_fields=["proxy"])

        ProxyProfile.objects.filter(pk__in=proxy_ids).delete()

        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({
            "toast": {"type": "success", "message": f"{count} proxy(s) excluido(s)."},
            "proxyTableRefresh": True,
        })
        return resp


# ── Sync ──────────────────────────────────────────────────────────────────────

class ProxySyncView(LoginRequiredMixin, View):
    """POST /proxy/sync/ — sync proxies from Webshare.io."""

    def post(self, request, *args, **kwargs):
        from .services import sync_webshare

        result = sync_webshare()

        if result["success"]:
            parts = []
            if result["created"]:
                parts.append(f"{result['created']} criados")
            if result["updated"]:
                parts.append(f"{result['updated']} atualizados")
            if result.get("rotated"):
                parts.append(f"{result['rotated']} rotacionados")
            if result["deactivated"]:
                parts.append(f"{result['deactivated']} desativados")
            detail = ", ".join(parts) if parts else "nenhuma alteração"
            msg = f"Sincronização concluída — {result['total']} proxies ({detail})."
            kind = "success"
        else:
            msg = f"Sincronização falhou: {result['error']}"
            kind = "error"

        resp = HttpResponse(status=200)
        resp["HX-Trigger"] = json.dumps({
            "toast": {"type": kind, "message": msg},
            "proxyTableRefresh": True,
        })
        return resp
