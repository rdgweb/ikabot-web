"""Minha organização > Plano (N-124) and the Asaas notices."""
import hmac
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView

from apps.orgs.models import Membership

from . import asaas, plans
from .ledger import charges
from .models import BillingAccount
from .services import account_for, active_subaccounts, handle_event, local, state_of

logger = logging.getLogger(__name__)


def _public_url(request, path: str) -> str:
    """N-126: behind the proxy the request looks like http; the Asaas only accepts the https address."""
    base = (settings.SITE_URL or settings.HUB_PUBLIC_URL or "").rstrip("/")
    if not base:
        base = request.build_absolute_uri("/").rstrip("/").replace("http://", "https://", 1)
    return base + path


def _monthly(account):
    from .services import monthly_value

    return monthly_value(account)


def _leave_to(request, url: str):
    """N-126: the Asaas page is another site — a boosted (HTMX) request must leave with a full page load,
    or the browser follows the redirect inside XHR and CORS blocks it."""
    if request.headers.get("HX-Request") == "true":
        from django.http import HttpResponse

        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


def _org_tabs(request, tab: str) -> dict:
    """The header of Minha organização (N-126)."""
    from apps.orgs.services import role_of

    role = Membership.OWNER if request.user.is_superuser else role_of(request.user, request.organization)
    return {"organization": request.organization, "tab": tab, "role": role}


def _is_owner(request) -> bool:
    from apps.access_control.policy import allowed
    return allowed(request.user, "organization.billing.manage", request.organization)


class PlanView(LoginRequiredMixin, TemplateView):
    """GET/POST /organizacao/plano/ — the organization's plan: choose, subscribe, change, cancel."""

    template_name = "billing/plan.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request, "organization", None) is None:
            raise Http404()
        from .services import billing_open

        if (request.user.is_authenticated and not (request.user.is_staff or request.user.is_superuser)
                and not billing_open()):
            from django.shortcuts import redirect

            return redirect("/organizacao/")                  # N-208: no plan while the beta runs
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from apps.accounts import platform_agent
        from apps.accounts.models import Account

        from .ledger import withdrawal
        from .services import current_choice, subscribed, upgrade_cost

        ctx = super().get_context_data(**kwargs)
        organization = self.request.organization
        account = account_for(organization)
        active = active_subaccounts(organization)
        paying = subscribed(account)
        choice = {**current_choice(organization), **(account.link_choice or {})}
        lobbies = [{"account": row, "agent": choice[str(row.pk)]["agent"], "proxies": choice[str(row.pk)]["proxies"],
                    "own_proxies": not row.platform_proxies and platform_agent.has_proxies(row)}
                   for row in Account._base_manager.filter(organization=organization, active=True).order_by("label")]
        agents, proxies = sum(1 for row in lobbies if row["agent"]), sum(1 for row in lobbies if row["proxies"])
        agent_extra = plans.ADDON_AGENT * plans.agents_for(agents)
        extra = agent_extra + plans.ADDON_PROXIES * proxies
        top = plans.TIERS[-1][0]
        chosen = account.limit if paying else max(account.link_limit or 0, plans.tier_for(active))
        sizes = [{"limit": limit, "price": plans.brl(price), "total": plans.brl(price + extra), "value": str(price),
                  "fits": active <= limit or (paying and limit < account.limit), "current": paying and limit == account.limit,
                  "suggested": not paying and limit == plans.tier_for(active), "chosen": limit == chosen,
                  "now": plans.brl(upgrade_cost(account, limit)) if paying and limit > account.limit else "",
                  "later": paying and limit < account.limit} for limit, price in plans.TIERS]
        paid_rows = charges(organization, 24)
        ctx.update({
            "account": account, "state": state_of(account), "active": active, "can_change": _is_owner(self.request),
            "configured": asaas.configured(), "sandbox": settings.ASAAS_SANDBOX, "subscribed": paying,
            "options": sizes, "chosen": chosen,
            "big": {"first": top + plans.ABOVE_STEP, "step": plans.ABOVE_STEP, "last": plans.ABOVE_MAX, "each": str(plans.ABOVE_EACH),
                    "value": chosen if chosen > top else top + plans.ABOVE_STEP, "chosen": chosen > top,
                    "current": paying and account.limit > top},
            "lobbies": lobbies, "agent_addons": agents, "addons": proxies, "extra": str(extra),
            "agent_price": str(plans.ADDON_AGENT), "proxy_price": str(plans.ADDON_PROXIES),
            "agents": plans.agents_for(agents), "per_agent": plans.ACCOUNTS_PER_AGENT, "agent_total": plans.brl(agent_extra), "proxy_total": plans.brl(plans.ADDON_PROXIES * proxies),
            "agent_unit_price": plans.brl(plans.ADDON_AGENT), "proxy_unit_price": plans.brl(plans.ADDON_PROXIES),
            "full": not paying and platform_agent.slots_left() < 1 and platform_agent.seats_left(organization) < 1,
            "price": plans.brl(account.price) if account.price else "", "monthly": plans.brl(_monthly(account)) if paying else "",
            "upgrade_value": plans.brl(account.upgrade_value) if account.upgrade_payment_id else "",
            "returned": self.request.GET.get("ok") == "1", "charges": paid_rows, "withdraw_days": plans.WITHDRAW_DAYS,
            "withdrawal": withdrawal(account), "refund_done": bool(account.refund_asked_at) and not any(row["state"] == "paid" for row in paid_rows),
            **_org_tabs(self.request, "plan"),
        })
        if ctx["withdrawal"]:
            ctx["withdrawal"]["text"] = plans.brl(ctx["withdrawal"]["value"])
        return ctx

    def post(self, request):
        if not _is_owner(request):
            raise Http404()
        account = account_for(request.organization)
        action = request.POST.get("action")
        try:
            if action == "cancel":
                self._cancel(request, account)
            elif action == "withdraw":
                self._withdraw(request, account)
            elif action == "keep":
                from .services import change_tier

                change_tier(account, request.organization, account.limit)
                messages.success(request, f"Faixa mantida: até {account.limit} subcontas.")
            else:
                limit = int(request.POST.get("limit") or 0)
                if limit not in plans.limits():
                    raise ValueError
                if account.subscription_id and account.status == BillingAccount.ACTIVE:
                    response = self._change(request, account, limit)
                    if response is not None:
                        return response
                elif limit < active_subaccounts(request.organization):
                    messages.error(request, f"Você tem mais de {limit} subcontas ativas. Pause algumas antes de escolher esta faixa.")
                else:
                    return self._subscribe(request, account, limit)
        except ValueError:
            messages.error(request, "Escolha uma das faixas.")
        except asaas.AsaasError as exc:
            messages.error(request, str(exc))
        return redirect("billing:plan")

    def _choice(self, request) -> dict:
        """N-239: where each GameForge account will run. The platform's agent always leaves through a proxy, so without
        proxies of its own the account takes the platform's too. Nothing sent for an account: it stays as it is."""
        from apps.accounts.models import Account
        from apps.accounts.platform_agent import has_proxies

        from .services import current_choice

        choice = current_choice(request.organization)
        for lobby in Account._base_manager.filter(organization=request.organization, pk__in=list(choice)):
            where = request.POST.get(f"run_{lobby.pk}")
            if where not in ("own", "platform"):
                continue
            agent = where == "platform"
            proxies = request.POST.get(f"proxies_{lobby.pk}") == "on"
            choice[str(lobby.pk)] = {"agent": agent, "proxies": proxies or (agent and (lobby.platform_proxies or not has_proxies(lobby)))}
        return choice

    @staticmethod
    def _addons_text(choice) -> str:
        from .services import addons_words

        return addons_words(sum(1 for row in choice.values() if row["agent"]), sum(1 for row in choice.values() if row["proxies"]))

    def _withdraw(self, request, account):
        """N-231: gives up in the first 7 days: everything paid goes back."""
        from apps.audit.services import record

        from .services import withdraw

        done = withdraw(account)
        if done is None:
            messages.error(request, "O prazo de desistência já passou.")
            return
        record("billing.withdrawn", target=request.organization, target_label=f"{request.organization.name} · {plans.brl(done['value'])}")
        messages.success(request, f"Assinatura encerrada. {plans.brl(done['value'])} voltam para quem pagou.")

    def _subscribe(self, request, account, limit):
        from apps.audit.services import record

        from .services import choice_refusal, choice_value

        choice = self._choice(request)
        price = choice_value(limit, choice)        # N-231: the first charge is the monthly total the page shows
        refusal = choice_refusal(request.organization, choice)
        if refusal:
            messages.error(request, refusal)
            return redirect("billing:plan")
        if (account.link_id and account.link_limit == limit and account.link_url and account.link_value == price
                and account.link_choice == choice):
            return _leave_to(request, account.link_url)
        if account.link_id:
            try:
                asaas.delete_payment_link(account.link_id)
            except asaas.AsaasError:
                pass                                                    # an old link left behind is harmless
        link_id, url = asaas.create_payment_link(
            organization=request.organization, limit=limit, value=price, addons=self._addons_text(choice),
            success_url=_public_url(request, "/organizacao/plano/?ok=1"),
        )
        account.link_id, account.link_url, account.link_limit, account.link_value = link_id, url, limit, price
        account.link_choice = choice
        account.save(update_fields=["link_id", "link_url", "link_limit", "link_value", "link_choice", "updated_at"])
        record("billing.checkout", target=request.organization, target_label=f"até {limit} subcontas · {plans.brl(price)}")
        return _leave_to(request, url)

    def _change(self, request, account, limit):
        """N-124: up = pay the prorated difference first; down = from the next due date."""
        from django.utils import timezone

        from apps.audit.services import record

        from .services import change_tier

        old = account.limit
        outcome = change_tier(account, request.organization, limit)
        price = plans.brl(plans.price_for(limit))
        if outcome["kind"] == "kept":
            messages.success(request, f"Faixa mantida: até {limit} subcontas.")
            return None
        if outcome["kind"] == "down":
            when = local(outcome["when"]).strftime("%d/%m")
            record("billing.changed", target=request.organization, target_label=f"{old} → {limit} subcontas em {when} · {price}")
            messages.success(request, f"A faixa passa para até {limit} subcontas ({price}/mês) no vencimento de {when}. "
                                      f"Até lá continua a atual.")
            return None
        if outcome["kind"] == "up-free":
            record("billing.changed", target=request.organization, target_label=f"{old} → {limit} subcontas · {price}")
            messages.success(request, f"Faixa agora é até {limit} subcontas; a próxima cobrança já vem com {price}.")
            return None
        record("billing.changed", target=request.organization,
               target_label=f"{old} → {limit} subcontas · diferença {plans.brl(outcome['cost'])}")
        return _leave_to(request, outcome["url"])

    def _cancel(self, request, account):
        from apps.audit.services import record

        if not account.subscription_id or account.status != BillingAccount.ACTIVE:
            return
        asaas.cancel_subscription(account.subscription_id)
        account.status = BillingAccount.CANCELED
        account.save(update_fields=["status", "updated_at"])
        if account.paid_until:
            from apps.proxy.platform import schedule_all_off

            schedule_all_off(request.organization, account.paid_until)   # N-129: add-ons end with the paid period
            from apps.accounts.platform_agent import schedule_all_off as agents_off

            agents_off(request.organization, account.paid_until)
        record("billing.canceled", target=request.organization, target_label=request.organization.name)
        messages.success(request, "Assinatura cancelada. O plano vale até o fim do período já pago.")


class ReceiptView(PlanView):
    """GET /organizacao/plano/recibo/<payment>/ — the receipt of one payment, to print or save as PDF."""

    template_name = "billing/receipt.html"

    def get_context_data(self, **kwargs):
        row = next((row for row in charges(self.request.organization, None)
                    if row["id"] == self.kwargs["payment"] and row.get("paid_at")), None)
        if row is None or not _is_owner(self.request):
            raise Http404()
        return {"row": row, "organization": self.request.organization, "value": plans.brl(row["value"] or 0), "view": self,
                "back": "/organizacao/plano/"}

    http_method_names = ["get", "head"]


@csrf_exempt
def asaas_webhook(request):
    """POST /api/billing/asaas/ — authenticated by the token set on the webhook; always quick."""
    token = settings.ASAAS_WEBHOOK_TOKEN
    if request.method != "POST" or not token:
        raise Http404()
    given = request.META.get("HTTP_ASAAS_ACCESS_TOKEN", "")
    if not hmac.compare_digest(given.encode(), token.encode()):
        logger.warning("Asaas webhook with a wrong token")
        return JsonResponse({"error": "unauthorized"}, status=401)
    if len(request.body) > 65536:
        return JsonResponse({"error": "too large"}, status=413)
    try:
        payload = json.loads(request.body)
    except ValueError:
        return JsonResponse({"error": "invalid"}, status=400)
    result = handle_event(payload if isinstance(payload, dict) else {})
    return JsonResponse({"received": True, "result": result})
