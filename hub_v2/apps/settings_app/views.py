"""
Views para configuracoes do sistema.
"""

import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.views import View
from django.views.generic import TemplateView, UpdateView

from core.encryption import decrypt, encrypt
from .forms import AppSettingForm, WebshareSettingsForm, IkabotApiSettingsForm, AgentSecurityForm, AgentDeploySettingsForm, SnapshotPolicyForm, SpyIntelSettingsForm
from .models import AppSetting


def _get_setting(key, default=""):
    try:
        return AppSetting.objects.get(key=key).value
    except AppSetting.DoesNotExist:
        return default


def _set_setting(key, value):
    AppSetting.objects.update_or_create(key=key, defaults={"value": value})


def _get_encrypted_setting(key, default=""):
    raw = _get_setting(key, "")
    if not raw:
        return default
    try:
        return decrypt(raw)
    except Exception:
        return default


def _set_encrypted_setting(key, value):
    _set_setting(key, encrypt(value))


STATE_LABELS = {"ok": "Pronto", "warn": "Conferir", "missing": "Faltando", "optional": "Opcional"}


class SystemHealthView(LoginRequiredMixin, TemplateView):
    """GET /settings/saude/ - each piece the installation needs, tested for real (N-116).

    A block of Configurações, loaded after the page so the slow checks do not hold it.
    """

    template_name = "settings_app/partials/health.html"

    def get(self, request, *args, **kwargs):
        if request.headers.get("HX-Request") != "true":
            return redirect(f"{reverse('settings_app:list')}#saude")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from .first_steps import run_checks

        ctx = super().get_context_data(**kwargs)
        checks = run_checks(self.request)
        for item in checks:
            item["state_label"] = STATE_LABELS.get(item["state"], item["state"])
        ctx["checks"] = checks
        ctx["counts"] = {state: sum(1 for item in checks if item["state"] == state) for state in STATE_LABELS}
        return ctx


class TourDoneView(LoginRequiredMixin, View):
    """POST: the welcome tour was shown to this user; it does not start by itself again."""

    def post(self, request):
        from .tour import mark_done

        mark_done(request.user)
        return HttpResponse(status=204)


class TourStateView(LoginRequiredMixin, View):
    """GET: what the installation already has; the tour adapts each step to it."""

    def get(self, request):
        from django.http import JsonResponse
        from django.utils.cache import add_never_cache_headers

        from .tour import state

        response = JsonResponse(state(getattr(request, "organization", None)))
        add_never_cache_headers(response)      # the tour polls it while it waits for the agent, the account or the worlds
        return response


class TourToggleView(LoginRequiredMixin, View):
    """POST: switch the welcome tour; switching it on shows it once more to every user."""

    def post(self, request):
        from .tour import set_enabled

        enabled = request.POST.get("enabled") == "1"
        set_enabled(enabled)
        messages.success(request, "Tour ligado: cada usuário vai vê-lo uma vez ao entrar." if enabled else "Tour desligado.")
        return redirect("settings_app:list")


class ControlPanelToggleView(LoginRequiredMixin, View):
    """N-474: POST - the panel over the game on or off; worth from the next page the game opens."""

    def post(self, request):
        from apps.manual_control.panel import SETTING_KEY

        _set_setting(SETTING_KEY, "1" if request.POST.get("enabled") == "1" else "0")
        return redirect("settings_app:list")


class BuildingTablesToggleView(LoginRequiredMixin, View):
    """N-346: POST - the buildings' table kept in the hub first (on) or always ika-tools (off)."""

    def post(self, request):
        from apps.jobs.services.building_tables import SETTING_KEY

        enabled = request.POST.get("enabled") == "1"
        _set_setting(SETTING_KEY, "1" if enabled else "0")
        messages.success(request, "Tabela de edifícios: usando a guardada no hub." if enabled
                         else "Tabela de edifícios: usando o ika-tools.")
        return redirect("settings_app:list")


class SettingsPageView(LoginRequiredMixin, TemplateView):
    template_name = "settings_app/page.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        from .operations import diagnostics
        ctx.update(diagnostics())
        ws_key = _get_encrypted_setting("webshare_api_key", "")
        ctx["webshare_form"] = WebshareSettingsForm()
        ctx["webshare_configured"] = bool(ws_key)
        ctx["webshare_masked"] = ("*" * 8 + ws_key[-6:]) if len(ws_key) > 6 else ("*" * len(ws_key) if ws_key else "")

        ika_url = _get_setting("ikabotapi_url", settings.IKABOTAPI_URL)
        ctx["ikabotapi_form"] = IkabotApiSettingsForm(initial={"url": ika_url})
        ctx["ikabotapi_url"] = ika_url

        agent_token = settings.AGENT_TOKEN
        allowed_ips = _get_setting("agent_allowed_ips", settings.AGENT_ALLOWED_IPS)
        ctx["agent_form"] = AgentSecurityForm(initial={"allowed_ips": allowed_ips})
        ctx["agent_deploy_form"] = AgentDeploySettingsForm(initial={
            "hub_url": _get_setting("agent_deploy_hub_url", ""),
            "redis_url": _get_setting("agent_deploy_redis_url", ""),
            "agent_image": _get_setting("agent_deploy_image", "blackoneal/ikabot-web-agent:latest"),
        })
        ctx["agent_token"] = agent_token
        ctx["agent_token_masked"] = ("*" * 8 + agent_token[-6:]) if len(agent_token) > 6 else "*" * len(agent_token)

        ctx["snapshot_policy_form"] = SnapshotPolicyForm(initial={
            "snapshot_stale_seconds": _get_setting("snapshot_stale_seconds", "7200"),
            "building_options_stale_seconds": _get_setting("building_options_stale_seconds", "21600"),
            "running_job_recovery_grace_seconds": _get_setting("running_job_recovery_grace_seconds", "300"),
            "running_job_lease_seconds": _get_setting("running_job_lease_seconds", "180"),
            "blackbox_timeout_seconds": _get_setting("blackbox_timeout_seconds", "45"),
            "login_locale": _get_setting("login_locale", ""),
            "login_timezone_id": _get_setting("login_timezone_id", ""),
        })

        from .utils import get_int_setting as _get_int_setting
        ctx["auto_archive_days"] = _get_int_setting("workflow_auto_archive_days", 30)
        ctx["auto_archive_last_run"] = _get_setting("workflow_auto_archive_last_run", "")
        ctx["workflow_max_runs"] = _get_int_setting("workflow_max_runs_per_workflow", 150)
        from .retention import get_policy, POLICY_KEY
        from .retention_views import RetentionPolicyForm
        from .models import RetentionRun
        ctx["retention_form"] = RetentionPolicyForm(initial=get_policy())
        ctx["retention_runs"] = RetentionRun.objects.filter(user=self.request.user).order_by("-created_at")[:5]

        spy_settings = dict(AppSetting.objects.filter(key__in=SpyIntelSettingsForm.labels).values_list("key", "value"))
        ctx["spy_intel_form"] = SpyIntelSettingsForm(initial=spy_settings)

        from apps.telemetry.services import TELEMETRY_KEYS, status_context
        ctx.update(status_context())

        from .tour import DONE_PREFIX, ENABLED_KEY, is_enabled
        ctx["tour_enabled"] = is_enabled()

        from apps.jobs.services.building_tables import SETTING_KEY as BUILDING_TABLES_KEY, copy_info, local_tables_enabled
        ctx["building_tables_local"] = local_tables_enabled()
        ctx["building_tables_copy"] = copy_info()

        from apps.manual_control.panel import SETTING_KEY as CONTROL_PANEL_KEY, enabled as control_panel_enabled
        ctx["control_panel"] = control_panel_enabled()

        from .proxy_saving import KEYS as PROXY_SAVING_KEYS, card as proxy_saving_card
        ctx["px"] = proxy_saving_card()

        ctx["generic_settings"] = AppSetting.objects.exclude(key__startswith=DONE_PREFIX).exclude(
            key__in=[
                "webshare_api_key",
                "ikabotapi_url",
                "agent_allowed_ips",
                "agent_deploy_hub_url",
                "agent_deploy_redis_url",
                "agent_deploy_image",
                "workflow_auto_archive_days",
                "workflow_auto_archive_last_run",
                "workflow_max_runs_per_workflow",
                POLICY_KEY,
                "snapshot_stale_seconds",
                "building_options_stale_seconds",
                "running_job_recovery_grace_seconds",
                "running_job_lease_seconds",
                "blackbox_timeout_seconds",
                "login_locale",
                "login_timezone_id",
                *SpyIntelSettingsForm.labels,
                ENABLED_KEY,
                BUILDING_TABLES_KEY,
                CONTROL_PANEL_KEY,
                *PROXY_SAVING_KEYS,
                *TELEMETRY_KEYS,
            ]
        ).order_by("key")

        return ctx


class WebshareSaveView(LoginRequiredMixin, View):
    def post(self, request):
        form = WebshareSettingsForm(request.POST)
        if form.is_valid():
            api_key = form.cleaned_data["api_key"]
            if api_key:
                _set_encrypted_setting("webshare_api_key", api_key)
                messages.success(request, "Chave API Webshare salva.")
            else:
                messages.info(request, "Nenhuma alteração (campo vazio).")
        return redirect("settings_app:list")


class WebshareTestView(LoginRequiredMixin, View):
    def post(self, request):
        from .services import test_webshare

        api_key = _get_encrypted_setting("webshare_api_key", "")
        if not api_key:
            api_key = getattr(settings, "WEBSHARE_API_KEY", "")

        result = test_webshare(api_key)
        if result["success"]:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs" style="background: #e8f2e0;">'
                '<i class="bi bi-check-circle-fill" style="color: var(--ik-good);"></i>'
                f'<span>Conexao OK - <strong>{result["proxy_count"]}</strong> proxies encontrados</span>'
                '</div>'
            )
        else:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs" style="background: #fde8e5;">'
                '<i class="bi bi-x-circle-fill" style="color: var(--ik-bad);"></i>'
                f'<span>{result["error"]}</span>'
                '</div>'
            )
        return HttpResponse(html)


class IkabotApiSaveView(LoginRequiredMixin, View):
    def post(self, request):
        form = IkabotApiSettingsForm(request.POST)
        if form.is_valid():
            url = form.cleaned_data["url"]
            if url:
                _set_setting("ikabotapi_url", url)
                messages.success(request, "URL do ikabotapi salva.")
            else:
                messages.info(request, "Nenhuma alteração (campo vazio).")
        return redirect("settings_app:list")


class IkabotApiTestView(LoginRequiredMixin, View):
    def post(self, request):
        from .services import test_ikabotapi

        url = _get_setting("ikabotapi_url", getattr(settings, "IKABOTAPI_URL", ""))
        result = test_ikabotapi(url)
        if result["success"]:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs" style="background: #e8f2e0;">'
                '<i class="bi bi-check-circle-fill" style="color: var(--ik-good);"></i>'
                f'<span>Conexao OK - {result["detail"]}</span>'
                '</div>'
            )
        else:
            html = (
                '<div class="flex items-center gap-2 px-3 py-2 rounded text-xs" style="background: #fde8e5;">'
                '<i class="bi bi-x-circle-fill" style="color: var(--ik-bad);"></i>'
                f'<span>{result["error"]}</span>'
                '</div>'
            )
        return HttpResponse(html)


class AgentSecuritySaveView(LoginRequiredMixin, View):
    def post(self, request):
        form = AgentSecurityForm(request.POST)
        if form.is_valid():
            _set_setting("agent_allowed_ips", form.cleaned_data["allowed_ips"])
            messages.success(request, "Configuração de segurança do agent salva.")
        return redirect("settings_app:list")


class AgentDeploySettingsSaveView(LoginRequiredMixin, View):
    def post(self, request):
        form = AgentDeploySettingsForm(request.POST)
        if form.is_valid():
            _set_setting("agent_deploy_hub_url", form.cleaned_data["hub_url"].strip())
            _set_setting("agent_deploy_redis_url", form.cleaned_data["redis_url"].strip())
            _set_setting("agent_deploy_image", form.cleaned_data["agent_image"].strip())
            messages.success(request, "Configuração de deploy do agent salva.")
        else:
            messages.error(request, "Não foi possível salvar a configuração de deploy do agent.")
        return redirect("settings_app:list")


class SnapshotPolicySaveView(LoginRequiredMixin, View):
    def post(self, request):
        form = SnapshotPolicyForm(request.POST)
        if form.is_valid():
            _set_setting("snapshot_stale_seconds", str(form.cleaned_data["snapshot_stale_seconds"]))
            _set_setting("building_options_stale_seconds", str(form.cleaned_data["building_options_stale_seconds"]))
            _set_setting("running_job_recovery_grace_seconds", str(form.cleaned_data["running_job_recovery_grace_seconds"]))
            _set_setting("running_job_lease_seconds", str(form.cleaned_data["running_job_lease_seconds"]))
            if form.cleaned_data.get("blackbox_timeout_seconds"):
                _set_setting("blackbox_timeout_seconds", str(form.cleaned_data["blackbox_timeout_seconds"]))
            # N-74: so quando o formulario traz os campos (um post antigo nao apaga a escolha)
            for key in ("login_locale", "login_timezone_id"):
                if key in request.POST:
                    _set_setting(key, form.cleaned_data.get(key) or "")
            messages.success(request, "Política de snapshot salva.")
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
        return redirect("settings_app:list")


class SettingEditView(LoginRequiredMixin, UpdateView):
    model = AppSetting
    form_class = AppSettingForm
    template_name = "settings_app/setting_edit.html"
    slug_field = "key"
    slug_url_kwarg = "key"
    success_url = reverse_lazy("settings_app:list")

    def form_valid(self, form):
        messages.success(self.request, f"Setting '{form.instance.key}' salva.")
        return super().form_valid(form)

    def get_object(self, queryset=None):
        return AppSetting.objects.get(pk=self.kwargs["key"])


class AutoArchiveWorkflowsView(LoginRequiredMixin, View):
    def post(self, request):
        from datetime import timedelta
        from django.utils import timezone
        from django.db.models import Q
        from apps.jobs.models import Workflow
        try:
            days = max(1, int(request.POST.get("days", 30)))
        except (ValueError, TypeError):
            days = 30
        _set_setting("workflow_auto_archive_days", str(days))
        cutoff = timezone.now() - timedelta(days=days)
        qs = Workflow.objects.filter(
            archived_at__isnull=True,
            status__in=("finished", "cancelled"),
        ).filter(
            Q(last_event_at__lt=cutoff) | Q(last_event_at__isnull=True, updated_at__lt=cutoff)
        )
        count = qs.update(archived_at=timezone.now())
        _set_setting("workflow_auto_archive_last_run", timezone.now().strftime("%d/%m/%Y %H:%M"))
        messages.success(request, f"{count} workflow(s) arquivado(s).")
        return redirect("settings_app:list")

class SaveSpyIntelSettingsView(LoginRequiredMixin, View):
    def post(self, request):
        from django.db import transaction
        form = SpyIntelSettingsForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                for key, value in form.cleaned_data.items():
                    _set_setting(key, str(value))
            messages.success(request, "Validades de espionagem salvas. As novas regras serão aplicadas nas próximas coletas.")
        else:
            messages.error(request, "Confira os campos de espionagem. Use prazos entre 1 e 8.760 horas e um limite positivo.")
        return redirect(reverse("settings_app:list") + "#espionagem")


class SaveMaxRunsView(LoginRequiredMixin, View):
    def post(self, request):
        try:
            max_runs = max(10, min(10000, int(request.POST.get("max_runs", 150))))
        except (ValueError, TypeError):
            max_runs = 150
        _set_setting("workflow_max_runs_per_workflow", str(max_runs))
        messages.success(request, f"Máximo de execuções por workflow salvo: {max_runs}.")
        return redirect("settings_app:list")
