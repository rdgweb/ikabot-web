"""N-203: Organizações — the system's administrator over every organization."""
from datetime import datetime, time

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from . import system
from .models import Organization


class SystemOnly(LoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        from core.access import platform_admin
        if request.user.is_authenticated and not platform_admin(request.user):
            raise Http404()
        return super().dispatch(request, *args, **kwargs)


def _base(request) -> str:
    return "base_partial.html" if request.headers.get("HX-Request") == "true" else "base.html"


class OrganizationsView(SystemOnly):
    def get(self, request):
        from apps.billing.plans import ACCOUNTS_PER_AGENT
        from apps.billing.quotas import trial_lobbies
        from apps.billing.services import billing_open
        from .system_capacity import capacity_overview, money_overview

        rows = [system.overview(org) for org in Organization._base_manager.order_by("-created_at")]
        return render(request, "orgs/system_list.html", {"rows": rows, "base_template": _base(request),
                                                         "capacity": capacity_overview(), "trial_lobbies": trial_lobbies(), "accounts_per_agent": ACCOUNTS_PER_AGENT,
                                                         "billing_open": billing_open(), "money": money_overview(rows),
                                                         "tab": request.GET.get("aba") if request.GET.get("aba") in ("maquinas", "cobranca") else "lista"})

    def post(self, request):
        """N-208: open or close subscriptions for every customer."""
        from apps.audit.services import record
        from apps.billing.services import set_billing_open

        if request.POST.get("action") in {"capacity_on", "capacity_off"}:
            from apps.accounts.models import DockerHost

            host = get_object_or_404(DockerHost._base_manager, pk=request.POST.get("host"), active=True)
            host.capacity_enabled = request.POST["action"] == "capacity_on"
            host.save(update_fields=["capacity_enabled", "updated_at"])
            record("dockerhost.capacity_changed", target=host, target_label=host.name,
                   details={"enabled": host.capacity_enabled})
            messages.success(request, "Preferência de coleta salva.")
            return self._back("maquinas")

        if request.POST.get("action") in {"host_limit", "host_drain", "host_open"}:
            return self._host(request, record)
        if request.POST.get("action") == "trial_lobbies":
            from apps.billing.quotas import TRIAL_LOBBIES_KEY
            from apps.settings_app.utils import set_setting

            try:
                limit = max(0, min(50, int(request.POST.get("lobbies") or "")))
            except ValueError:
                messages.error(request, "Informe um número.")
                return self._back("cobranca")
            set_setting(TRIAL_LOBBIES_KEY, str(limit))
            record("billing.trial_lobbies", target_label=f"{limit} por organização em teste")
            messages.success(request, f"Teste: até {limit} conta(s) com agente ou proxies da plataforma.")
            return self._back("cobranca")

        on = request.POST.get("action") == "billing_open"
        set_billing_open(on)
        record("billing.subscriptions_opened" if on else "billing.subscriptions_closed", target_label="Assinaturas")
        messages.success(request, "Assinaturas abertas para os clientes." if on else "Assinaturas fechadas: o plano sumiu das telas dos clientes.")
        return self._back("cobranca")

    @staticmethod
    def _back(tab):
        from django.urls import reverse

        return redirect(f"{reverse('system-organizations')}?aba={tab}")

    def _host(self, request, record):
        """N-260: how many agents a machine may take, and maintenance (no new ones; the running ones stay)."""
        from apps.accounts.models import DockerHost

        host = get_object_or_404(DockerHost._base_manager, pk=request.POST.get("host"), active=True)
        if request.POST["action"] == "host_limit":
            raw = (request.POST.get("limit") or "").strip()
            try:
                host.platform_limit = max(0, min(500, int(raw))) if raw else None
            except ValueError:
                messages.error(request, "Informe um número.")
                return self._back("maquinas")
        else:
            host.platform_drain = request.POST["action"] == "host_drain"
        host.save(update_fields=["platform_limit", "platform_drain", "updated_at"])
        record("dockerhost.platform_changed", target=host, target_label=host.name,
               details={"limit": host.platform_limit, "maintenance": host.platform_drain})
        messages.success(request, f"{host.name}: salvo.")
        return self._back("maquinas")


class OrganizationView(SystemOnly):
    def get(self, request, pk):
        org = get_object_or_404(Organization._base_manager, pk=pk)
        row = system.overview(org)
        if row["is_platform"]:
            from apps.accounts.models import AgentProvisionRequest
            for item in row["accounts"]:
                account = item["account"]
                item["provision"] = AgentProvisionRequest._base_manager.filter(
                    node_ref=account.platform_agent_node_id, action="create"
                ).order_by("-created_at").first()
        from apps.billing.ledger import charges

        return render(request, "orgs/system_detail.html", {"row": row, "base_template": _base(request), "charges": charges(org),
                                                           "today": timezone.localdate()})

    def _billing(self, request, org, action):
        """N-231: the hub's subscription against the Asaas'; the value is corrected only when asked."""
        from apps.audit.services import record
        from apps.billing import asaas, plans
        from apps.billing.ledger import charges, compare
        from apps.billing.services import account_for

        account = account_for(org)
        try:
            found = compare(account)
            if action == "billing_fix" and found.get("fix"):
                asaas.update_subscription_value(account.subscription_id, found["expected"], "IkaHub — plano e adicionais")
                record("billing.value_fixed", target=org, target_label=f"{org.name} · {plans.brl(found['expected'])}")
                messages.success(request, f"Próxima cobrança corrigida para {plans.brl(found['expected'])}.")
                found = compare(account)
        except asaas.AsaasError as exc:
            messages.error(request, str(exc))
            return redirect("system-organization", pk=org.pk)
        return render(request, "orgs/system_detail.html", {"row": system.overview(org), "base_template": _base(request), "charges": charges(org),
                                                           "today": timezone.localdate(), "billing_check": found})

    def _refund(self, request, org):
        """N-231: the administrator gives one payment back, whole."""
        from apps.audit.services import record
        from apps.billing import asaas, plans
        from apps.billing.ledger import charges

        row = next((row for row in charges(org, None) if row["id"] == request.POST.get("payment") and row["state"] == "paid"), None)
        if row is None:
            raise Http404()
        try:
            url = asaas.refund(row["id"], row["type"], "Devolução")
        except asaas.AsaasError as exc:
            messages.error(request, str(exc))
            return
        record("billing.refunded", target=org, target_label=f"{org.name} · {plans.brl(row['value'] or 0)}")
        messages.success(request, f"Devolução de {plans.brl(row['value'] or 0)} pedida ao Asaas." + (f" Boleto: o cliente informa a conta em {url}" if url else ""))

    def post(self, request, pk):
        from apps.accounts.models import Account
        from apps.billing.services import account_for, set_agent_addon, set_proxy_addon

        org = get_object_or_404(Organization._base_manager, pk=pk)
        action = request.POST.get("action", "")
        try:
            if action == "extend":
                days = max(1, min(365, int(request.POST.get("days") or 7)))
                system.extend_trial(org, days)
                messages.success(request, f"Teste estendido em {days} dias.")
            elif action in ("exempt", "unexempt"):
                system.set_exempt(org, action == "exempt")
                messages.success(request, "Organização isenta." if action == "exempt" else "Isenção retirada.")
            elif action == "courtesy":
                raw = request.POST.get("until") or ""
                until = timezone.make_aware(datetime.combine(datetime.strptime(raw, "%Y-%m-%d").date(), time(23, 59)))
                system.set_courtesy(org, until)
                messages.success(request, f"Proxies e agente da plataforma sem cobrança até {until:%d/%m/%Y}.")
            elif action == "courtesy_off":
                system.set_courtesy(org, None)
                messages.success(request, "Cortesia retirada.")
            elif action in ("lobby_limit", "lobby_limit_off"):
                limit = max(0, min(500, int(request.POST.get("lobbies") or 0))) if action == "lobby_limit" else None
                system.set_lobby_limit(org, limit)
                messages.success(request, f"Limite salvo: {limit}." if limit is not None else "Limite padrão de volta.")
            elif action == "refund":
                self._refund(request, org)
            elif action in ("billing_check", "billing_fix"):
                return self._billing(request, org, action)
            elif action in ("sharing_off", "sharing_on"):
                from apps.audit.services import record
                from apps.espionage.services.sharing import set_blocked

                set_blocked(org, action == "sharing_off")
                record("organization.sharing_off" if action == "sharing_off" else "organization.sharing_on", target=org, target_label=org.name)
                messages.success(request, "Fora do compartilhamento de espionagem." if action == "sharing_off" else "De volta ao compartilhamento de espionagem.")
            elif action in ("pause", "resume"):
                system.set_active(org, action == "resume")
                messages.success(request, "Organização reativada." if action == "resume" else "Organização pausada.")
            elif action == "internal_agent_on":
                from apps.accounts.platform_agent import provision
                from apps.audit.services import record
                from .services import DEFAULT_SLUG

                if org.slug != DEFAULT_SLUG or not org.active:
                    raise Http404()
                account = get_object_or_404(Account._base_manager, pk=request.POST.get("account"), organization=org)
                try:
                    provision(account, internal=True)
                except RuntimeError as exc:
                    messages.error(request, str(exc))
                else:
                    record("organization.internal_agent_on", target=account, target_label=account.label)
                    messages.success(request, f"{account.label}: acompanhe a implantação na lista de contas.")
            elif action in ("proxies_on", "proxies_off", "agent_on", "agent_off"):
                from .services import DEFAULT_SLUG

                if org.slug == DEFAULT_SLUG:
                    raise ValueError("A organização da plataforma usa os próprios nós e proxies: não tem adicionais.")
                account = get_object_or_404(Account._base_manager, pk=request.POST.get("account"), organization=org)
                on = action.endswith("_on")
                handler = set_proxy_addon if action.startswith("proxies") else set_agent_addon
                outcome = handler(account_for(org), account, on)
                if outcome.get("ok"):
                    from apps.audit.services import record

                    record(f"organization.{action}", target=account, target_label=account.label)
                    messages.success(request, f"{account.label}: {'ligado' if on else 'desligado'}.")
                else:
                    messages.error(request, f"{account.label}: {outcome.get('reason')}")
            elif action == "delete":
                if (request.POST.get("confirm_name") or "").strip() != org.name:
                    messages.error(request, "Para apagar, digite o nome exato da organização.")
                    return redirect("system-organization", pk=org.pk)
                done = system.delete_organization(org)
                messages.success(request, f"Organização {done['name']} apagada: {done['accounts']} conta(s); "
                                          f"{done['users_switched_off']} usuário(s) desligado(s).")
                return redirect("system-organizations")
        except ValueError as exc:
            messages.error(request, str(exc))
        return redirect("system-organization", pk=org.pk)
