"""
Account CRUD views.
"""

import json
from django.core.exceptions import ValidationError
from django.db import transaction

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse_lazy
from django.views import View
from django.views.generic import DetailView, CreateView, UpdateView, DeleteView

from apps.billing.quotas import plan_lock
from core.encryption import encrypt
from core.mixins.views import FilterSortListView
from ..avatars import avatar_bytes, avatar_url, clean_avatar
from ..models import Account, GameAccount
from ..filters import AccountFilter
from ..forms import AccountCreateForm, AccountEditForm
from ..services.discover_service import HELD_TEXT, held_by, may_turn_on


class AccountListView(FilterSortListView):
    model = Account
    filterset_class = AccountFilter
    template_name = "accounts/account_list.html"
    partial_template_name = "accounts/partials/account_table.html"
    paginate_by = 25
    ordering_fields = ["label", "email", "node__name", "created_at"]
    default_ordering = "label"
    queryset = Account.objects.select_related("node")


class AccountDetailView(LoginRequiredMixin, DetailView):
    model = Account
    template_name = "accounts/account_detail.html"
    context_object_name = "account"

    def get_queryset(self):
        return (
            super().get_queryset()
            .select_related("node")
            .prefetch_related(
                "game_accounts",
                "game_accounts__telegram_config",
            )
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        account = self.object

        # Telegram context (rendered server-side, no HTMX load)
        from apps.telegram.models import TelegramBotConfig, TelegramAccountConfig

        from apps.telegram.services.config import config_for

        bot_config = config_for(account=account)   # N-106: this organization's chat

        # Bulk-ensure TelegramAccountConfig exists for all game_accounts
        # in a single query instead of N get_or_create calls.
        game_accounts = list(account.game_accounts.all().order_by("server_id"))
        existing_ga_ids = set(
            TelegramAccountConfig.objects
            .filter(game_account__in=game_accounts)
            .values_list("game_account_id", flat=True)
        )
        missing = [
            TelegramAccountConfig(game_account=ga)
            for ga in game_accounts
            if ga.pk not in existing_ga_ids
        ]
        if missing:
            TelegramAccountConfig.objects.bulk_create(missing, ignore_conflicts=True)

        # Single query to fetch all configs, keyed by game_account_id
        tg_map = {
            tg.game_account_id: tg
            for tg in TelegramAccountConfig.objects.filter(
                game_account__in=game_accounts
            )
        }

        ga_configs = []
        for ga in game_accounts:
            tg = tg_map.get(ga.pk)
            ga_configs.append({
                "ga": ga,
                "tg": tg,
                "is_linked": bool(tg and tg.chat_id),
                "uses_global": not (tg and tg.chat_id) and bool(bot_config.chat_id),
            })

        from ..services import first_login
        from ..services.login_hold import login_hold

        ctx["first_login"] = first_login.panel(account)
        for ga in account.game_accounts.all():             # each character's own login wait (N-337), on its row
            ga.login_wait = login_hold(ga)
        ctx["bot_config"] = bot_config
        from apps.telegram.services.config import platform_bot

        ctx["bot_active"] = platform_bot().is_active      # N-126: the bot is the platform's; the chat is the organization's
        ctx["global_linked"] = bot_config.is_linked
        ctx["ga_configs"] = ga_configs
        ctx["has_any_linked"] = any(c["is_linked"] for c in ga_configs) or bot_config.is_linked
        return ctx


class AccountCreateView(LoginRequiredMixin, CreateView):
    model = Account
    form_class = AccountCreateForm
    template_name = "accounts/account_create.html"

    def get_success_url(self):
        """N-318: straight to the account's page, where the first login shows its result."""
        return reverse_lazy("accounts:account-detail", kwargs={"pk": self.object.pk})

    def get_initial(self):
        """?node=<pk>: the node just made (the platform's, from Nós or Proxies) comes chosen."""
        initial = super().get_initial()
        node = self.request.GET.get("node")
        if node:
            initial["node"] = node
        return initial

    def get_context_data(self, **kwargs):
        from apps.accounts import platform_agent, platform_reserve

        ctx = super().get_context_data(**kwargs)
        nodes = list(ctx["form"].fields["node"].queryset)
        ctx["platform_offer"] = platform_agent.offer_for(self.request.user, getattr(self.request, "organization", None))
        ctx["has_nodes"] = bool(nodes)
        ctx["platform_held"] = platform_reserve.live(organization=getattr(self.request, "organization", None)) if ctx["platform_offer"]["offered"] else None
        ctx["platform_node_ids"] = [str(n.pk) for n in nodes if platform_agent.is_waiting(n)]
        return ctx

    def form_valid(self, form):
        from apps.accounts import platform_agent
        from apps.accounts.services import first_login

        try:
            if platform_agent.is_waiting(form.cleaned_data.get("node")):
                response = self._with_platform_agent(form)
            else:
                response = super().form_valid(form)
            first_login.start(self.object)          # with or without a token: the login is proved now
            return response
        except ValidationError as exc:
            form.add_error(None, '; '.join(exc.messages))
            return self.form_invalid(form)

    def _with_platform_agent(self, form):
        """N-207: registered on the platform's node: the platform's proxies and agent go on (without charge in the trial),
        and the agent goes up on that same node."""
        from django.contrib import messages
        from django.shortcuts import redirect

        from apps.billing.services import account_for, set_agent_addon, set_proxy_addon

        organization = self.request.organization
        form.instance.organization = organization
        self.object = form.save()
        billing = account_for(organization)
        outcome = set_proxy_addon(billing, self.object, True)
        if outcome.get("ok"):
            try:
                outcome = set_agent_addon(billing, self.object, True)
            except RuntimeError as exc:
                outcome = {'ok': False, 'reason': str(exc)}
        if outcome.get("ok"):
            messages.success(self.request, f"Conta {self.object.label} criada; o agente da plataforma está subindo.")
        else:
            messages.warning(self.request, f"Conta {self.object.label} criada, mas o agente da plataforma não ligou: "
                                           f"{outcome.get('reason')} Tente de novo em Minha organização → Proxies e agente.")
        return redirect(self.get_success_url())


class AccountEditView(LoginRequiredMixin, UpdateView):
    model = Account
    form_class = AccountEditForm
    template_name = "accounts/account_edit.html"

    def get_success_url(self):
        return reverse_lazy("accounts:account-detail", kwargs={"pk": self.object.pk})

    def form_valid(self, form):
        from ..services import first_login

        # a new e-mail, password or token is proved right away (N-318); the other fields don't touch the login
        prove = any(form.cleaned_data.get(name) for name in ("password", "gf_token")) or "email" in form.changed_data
        try:
            response = super().form_valid(form)
        except ValidationError as exc:
            form.add_error(None, '; '.join(exc.messages))
            return self.form_invalid(form)
        if prove and self.object.active:
            first_login.start(self.object)
        return response


class AccountFirstLoginView(LoginRequiredMixin, View):
    """N-318: the first access card of an account. GET renews it while the login goes; POST tries again, with a new
    password or token when the last one was refused."""

    def _card(self, request, account, *, error="", before=""):
        from ..services import first_login

        state = first_login.panel(account)
        response = render(request, "accounts/partials/first_login.html", {"account": account, "first_login": state, "error": error})
        if before == "pending" and not (state and state["pending"]):
            response["HX-Refresh"] = "true"        # it ended: the characters below come with the page
        return response

    def get(self, request, pk):
        return self._card(request, get_object_or_404(Account.objects.select_related("node"), pk=pk), before="pending")

    def post(self, request, pk):
        from ..forms import normalize_gf_token
        from ..services import first_login

        account = get_object_or_404(Account.objects.select_related("node"), pk=pk)
        state = first_login.panel(account)
        if state is None or not state["can_retry"]:
            return self._card(request, account)
        password = request.POST.get("password") or ""
        try:
            token = normalize_gf_token(request.POST.get("gf_token", ""))
        except ValidationError as exc:
            return self._card(request, account, error="; ".join(exc.messages))
        if state["retry"] == "token" and not token:
            return self._card(request, account, error="Cole o token do lobby para tentar de novo.")
        if state["retry"] == "required" and not (token or password):
            return self._card(request, account, error="Informe a senha ou o token: repetir o mesmo login pode travar a conta.")
        fields = []
        if password:
            account.password_enc = encrypt(password)
            fields.append("password_enc")
        if token:
            account.gf_token_enc = encrypt(token)
            fields.append("gf_token_enc")
        if fields:
            account.save(update_fields=[*fields, "updated_at"])     # a new token already asks for the login (signals)
        first_login.start(account)
        return self._card(request, account)


class AccountDeleteView(LoginRequiredMixin, DeleteView):
    model = Account
    success_url = reverse_lazy("accounts:account-list")
    template_name = "accounts/account_confirm_delete.html"

    def form_valid(self, form):
        from django.contrib import messages
        from django.shortcuts import redirect
        try:
            return super().form_valid(form)
        except ValidationError as exc:
            messages.error(self.request, '; '.join(exc.messages))
            return redirect('accounts:account-detail', pk=self.object.pk)


def _over_plan(organization, more: int):
    """N-124: turning these sub-accounts on would go over the plan — answer with the reason."""
    from apps.billing.services import limit_message, room_for

    if more <= 0 or room_for(organization, more):
        return None
    resp = HttpResponse(status=204)
    resp["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": limit_message(organization)}})
    return resp


def _held():
    resp = HttpResponse(status=204)
    resp["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": HELD_TEXT}})
    return resp


class AccountToggleView(LoginRequiredMixin, View):
    """POST: toggle active status of a lobby account. Returns HTMX toast."""

    def post(self, request, pk):
        account = get_object_or_404(Account, pk=pk)
        with transaction.atomic():
            if not account.active:
                plan_lock(account.organization)      # N-301: two clicks for the last room of the plan
                refused = _over_plan(account.organization, GameAccount._base_manager.filter(account=account, active=True, blocked=False).count())
                if refused:
                    return refused
                if held_by(account) is not None:      # N-407: while it was off, another account took the lobby
                    return _held()
            account.active = not account.active
            account.save(update_fields=["active"])

        status_label = "ativada" if account.active else "desativada"
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Conta {account.label} {status_label}.",
            },
            "accountToggled": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountToggleView(LoginRequiredMixin, View):
    """POST: toggle active status of a GameAccount. Returns HTMX toast."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        if not ga.active and not may_turn_on(ga.account):
            return _held()
        with transaction.atomic():
            if not ga.active and not ga.blocked and ga.account.active:
                plan_lock(ga.account.organization)
                refused = _over_plan(ga.account.organization, 1)
                if refused:
                    return refused
            ga.active = not ga.active
            ga.save(update_fields=["active"])
        if ga.active:
            from apps.accounts.services.first_read import ask

            ask([ga])                              # N-425: only when it was never read

        status_label = "ativada" if ga.active else "desativada"
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Subconta {ga.name or ga.server_id} {status_label}.",
            },
            "gameAccountToggled": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountBuildTimeView(LoginRequiredMixin, View):
    """POST: update build_time_reduction for a GameAccount."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            value = int(request.POST.get("build_time_reduction", 0))
            value = max(0, min(100, value))
        except (ValueError, TypeError):
            value = 0
        ga.build_time_reduction = value
        ga.save(update_fields=["build_time_reduction"])
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Modificador de tempo de {ga.name or ga.server_id} atualizado para {value}%.",
            },
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountAvatarView(LoginRequiredMixin, View):
    """Imagem da conta (N-88).

    GET  devolve a imagem enviada pelo usuario (as da galeria sao arquivos estaticos).
    POST grava: avatar = caminho da galeria, data URI de imagem pequena, ou vazio para tirar.
    """

    def get(self, request, pk):
        ga = get_object_or_404(GameAccount.objects.only("avatar"), pk=pk)
        image = avatar_bytes(ga.avatar)
        if image is None:
            return HttpResponse(status=404)
        content_type, raw = image
        response = HttpResponse(raw, content_type=content_type)
        # o endereco muda (?v=) quando a imagem muda, entao pode ficar guardada
        response["Cache-Control"] = "private, max-age=31536000, immutable"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            ga.avatar = clean_avatar(request.POST.get("avatar", ""))
        except ValueError as exc:
            response = HttpResponse(json.dumps({"ok": False, "error": str(exc)}), status=400, content_type="application/json")
            response["HX-Trigger"] = json.dumps({"toast": {"type": "error", "message": str(exc)}})
            return response
        ga.save(update_fields=["avatar", "updated_at"])
        # o Painel do Jogo guarda os cartoes em cache
        from apps.game.services.dashboard_cache import bump_dashboard_cache_version

        bump_dashboard_cache_version()
        name = ga.name or ga.server_id
        message = f"Imagem de {name} atualizada." if ga.avatar else f"Imagem de {name} removida."
        response = HttpResponse(json.dumps({"ok": True, "url": avatar_url(ga)}), content_type="application/json")
        response["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": message}})
        return response


class GameAccountGovernmentTimeView(LoginRequiredMixin, View):
    """POST: update government_time_reduction for a GameAccount."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            value = int(request.POST.get("government_time_reduction", 0))
            value = max(0, min(100, value))
        except (ValueError, TypeError):
            value = 0
        ga.government_time_reduction = value
        ga.save(update_fields=["government_time_reduction"])
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Redução de governo de {ga.name or ga.server_id} atualizada para {value}%.",
            },
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountMarketToggleView(LoginRequiredMixin, View):
    """POST: toggle open_for_market for a GameAccount."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        ga.open_for_market = not ga.open_for_market
        ga.save(update_fields=["open_for_market"])
        state = "aberta" if ga.open_for_market else "fechada"
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"{ga.name or ga.server_id}: conta {state} para o mercado.",
            },
            "marketParticipantsChanged": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountPublicMarketToggleView(LoginRequiredMixin, View):
    """POST: N-350 -- open/close a GameAccount for buying in the general market (construction plans)."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        ga.open_for_public_market = not ga.open_for_public_market
        ga.save(update_fields=["open_for_public_market"])
        state = "aberta" if ga.open_for_public_market else "fechada"
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"{ga.name or ga.server_id}: conta {state} para comprar no mercado geral.",
            },
            "marketParticipantsChanged": True,
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountPublicMarketPriceView(LoginRequiredMixin, View):
    """POST: N-350 -- the highest gold per unit a GameAccount pays in the general market (0 = any)."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            value = max(0, int(request.POST.get("public_market_max_price", 0)))
        except (ValueError, TypeError):
            value = 0
        ga.public_market_max_price = value
        ga.save(update_fields=["public_market_max_price"])
        label = f"{value:,} de ouro por unidade".replace(",", ".") if value else "sem preço máximo"
        trigger = json.dumps({
            "toast": {"type": "success", "message": f"Mercado geral de {ga.name or ga.server_id}: {label}."},
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountSurplusSwapView(LoginRequiredMixin, View):
    """POST: N-356 -- the surplus swap of a GameAccount: toggle=1 turns it on/off, surplus_swap_pct (1-100) is the
    warehouse percentage above which a resource may be sold, surplus_swap_min_price the lowest price accepted."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        name = ga.name or ga.server_id
        if request.POST.get("toggle"):
            ga.surplus_swap_enabled = not ga.surplus_swap_enabled
            ga.save(update_fields=["surplus_swap_enabled"])
            message = (f"{name}: vende a sobra para pagar o que falta." if ga.surplus_swap_enabled
                       else f"{name}: não vende mais a sobra.")
        elif "surplus_swap_pct" in request.POST:
            try:
                value = min(100, max(1, int(request.POST.get("surplus_swap_pct") or 0)))
            except (ValueError, TypeError):
                value = 80
            ga.surplus_swap_pct = value
            ga.save(update_fields=["surplus_swap_pct"])
            message = f"{name}: sobra é o que passa de {value}% do armazém."
        elif "surplus_swap_min_price" in request.POST:
            try:
                value = max(0, int(request.POST.get("surplus_swap_min_price") or 0))
            except (ValueError, TypeError):
                value = 0
            ga.surplus_swap_min_price = value
            ga.save(update_fields=["surplus_swap_min_price"])
            message = (f"{name}: vende a sobra por no mínimo {value:,} de ouro por unidade.".replace(",", ".") if value
                       else f"{name}: vende a sobra pelo melhor pedido do momento.")
        else:
            return HttpResponse(status=400)
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = json.dumps({"toast": {"type": "success", "message": message},
                                         "marketParticipantsChanged": True})
        return resp


class GameAccountMarketStockView(LoginRequiredMixin, View):
    """POST: update market_min_stock for a GameAccount."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            value = max(0, int(request.POST.get("market_min_stock", 0)))
        except (ValueError, TypeError):
            value = 0
        if "unit" in request.POST:
            ga.market_min_stock_pct = request.POST.get("unit") == "pct"
        if ga.market_min_stock_pct:
            value = min(100, value)
        ga.market_min_stock = value
        ga.save(update_fields=["market_min_stock", "market_min_stock_pct"])
        shown = f"{value}%" if ga.market_min_stock_pct else f"{value:,} unidades".replace(",", ".")
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Reserva de estoque de {ga.name or ga.server_id} atualizada para {shown}.",
            },
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp


class GameAccountMarketGoldView(LoginRequiredMixin, View):
    """POST: update market_min_gold for a GameAccount."""

    def post(self, request, pk):
        ga = get_object_or_404(GameAccount, pk=pk)
        try:
            value = max(0, int(request.POST.get("market_min_gold", 0)))
        except (ValueError, TypeError):
            value = 0
        if "unit" in request.POST:
            ga.market_min_gold_pct = request.POST.get("unit") == "pct"
        if ga.market_min_gold_pct:
            value = min(100, value)
        ga.market_min_gold = value
        ga.save(update_fields=["market_min_gold", "market_min_gold_pct"])
        shown = f"{value}%" if ga.market_min_gold_pct else f"{value:,} moedas".replace(",", ".")
        trigger = json.dumps({
            "toast": {
                "type": "success",
                "message": f"Reserva de ouro de {ga.name or ga.server_id} atualizada para {shown}.",
            },
        })
        resp = HttpResponse(status=204)
        resp["HX-Trigger"] = trigger
        return resp

