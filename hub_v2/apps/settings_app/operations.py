"""Service policy, operator diagnostics and probes for external monitoring."""
import json
import os
from datetime import timedelta

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.contrib import messages
from django.db import connection
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.audit.services import record
from apps.notifications.mail import send_mail
from .models import AppSetting
from .retention_views import StaffOnly
from django.views import View

KEY = "service_policy_v1"


class PolicyForm(forms.Form):
    signup_limit = forms.IntegerField(label="Cadastros por IP em uma hora", min_value=1, max_value=100, initial=3)
    login_limit = forms.IntegerField(label="Erros de login até bloquear", min_value=2, max_value=20, initial=3)
    login_lock_minutes = forms.IntegerField(label="Bloqueio após os erros (minutos)", min_value=1, max_value=120, initial=10)
    login_account_limit = forms.IntegerField(label="Erros por hora, de qualquer lugar, até travar navegadores novos",
                                             min_value=5, max_value=200, initial=20)
    device_days = forms.IntegerField(label="Dias que um navegador fica conhecido", min_value=1, max_value=365, initial=90)
    grace_days = forms.IntegerField(label="Dias para cancelar exclusão", min_value=1, max_value=90, initial=14)
    trial_days = forms.IntegerField(label="Avisar antes do fim do teste (dias)", min_value=1, max_value=7, initial=2)
    offline_minutes = forms.IntegerField(label="Agente sem resposta (minutos)", min_value=3, max_value=60, initial=5)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound:                        # rules saved before a field existed keep working
            data = self.data.copy() if hasattr(self.data, "copy") else dict(self.data)
            for name, field in self.fields.items():
                data.setdefault(name, field.initial)
            self.data = data
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-input"


def policy():
    defaults = {name: field.initial for name, field in PolicyForm.base_fields.items()}
    raw = AppSetting.objects.filter(pk=KEY).values_list("value", flat=True).first()
    if raw:
        try:
            form = PolicyForm(json.loads(raw))
            if form.is_valid():
                return form.cleaned_data
        except (ValueError, TypeError):
            pass
    return defaults


class PolicyView(StaffOnly, View):
    def post(self, request):
        if request.POST.get("action") == "mail":
            from apps.users.account_services import profile_for
            if not settings.EMAIL_READY or not profile_for(request.user).email_is_verified():
                messages.error(request, "Configure o SMTP e confirme seu próprio e-mail antes do teste.")
            elif cache.add("ops:test-mail", True, 60):
                try:
                    sent = send_mail("Teste do Hub", "O envio de e-mail está funcionando.\n\n"
                                     f"• Enviado em: {timezone.localtime():%d/%m/%Y às %H:%M}\n• Para: {request.user.email}",
                                     None, [request.user.email], user=request.user, label="Teste de envio", tone="win")
                except Exception:
                    sent = False
                record("service.mail_test", user=request.user, result="ok" if sent else "failed")
                if sent:
                    messages.success(request, "SMTP aceitou a mensagem. Confira a caixa de entrada e os cabeçalhos SPF e DKIM.")
                else:
                    messages.error(request, "O servidor não confirmou o envio.")
            else:
                messages.error(request, "Aguarde um minuto antes de testar novamente.")
        else:
            form = PolicyForm(request.POST)
            if not form.is_valid():
                messages.error(request, "Confira os limites e prazos informados.")
            else:
                AppSetting.objects.update_or_create(pk=KEY, defaults={"value": json.dumps(form.cleaned_data)})
                record("service.policy", user=request.user, details=form.cleaned_data)
                messages.success(request, "Regras salvas. Prazos de exclusão já iniciados foram mantidos.")
        return redirect("/settings/#servico")


def offline_nodes():
    from apps.accounts.models import Node
    from django.db.models import Q
    cutoff = timezone.now() - timedelta(minutes=policy()["offline_minutes"])
    return Node._base_manager.filter(platform_managed=True, active=True, created_at__lte=cutoff).filter(
        Q(agent_last_seen_at__isnull=True) | Q(agent_last_seen_at__lt=cutoff))


@require_GET
def probe(request, component):
    # No host, account, node, version or exception details on public probes.
    if component not in ("panel", "agents", "worker"):
        raise Http404
    try:
        if component == "panel":
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                ok = cursor.fetchone()[0] == 1
            ok = ok and cache.set("service:probe", 1, 30) is not False and cache.get("service:probe") == 1
        elif component == "worker":
            ok = bool(cache.get("service:worker"))
        else:
            ok = not offline_nodes().exists()
    except Exception:
        ok = False
    return HttpResponse("ok" if ok else "unavailable", status=200 if ok else 503,
                        content_type="text/plain", headers={"Cache-Control": "no-store"})


def alert_chat():
    from apps.telegram.models import TelegramBotConfig
    override = os.environ.get("SERVICE_TELEGRAM_CHAT_ID", "").strip()
    if override:
        return override
    bot = TelegramBotConfig.objects.filter(pk=1, enabled=True).first()
    return bot.chat_id if bot and bot.is_active and bot.is_linked else ""


def check_monitors():
    import requests
    from apps.telegram.services.bot_api import send_message
    base = settings.HUB_PUBLIC_URL.rstrip("/")
    targets = {"Agentes": lambda: not offline_nodes().exists()}
    urls = {"Site": settings.SITE_URL, "Painel": base + "/health/panel/" if base else "",
            "Gateway": os.environ.get("SERVICE_GATEWAY_HEALTH_URL", "")}
    def reachable(url):
        with requests.get(url, timeout=7, stream=True) as response:
            return response.status_code == 200

    for name, url in urls.items():
        if url:
            targets[name] = lambda url=url: reachable(url)
    chat = alert_chat()
    previous = cache.get("service:monitor", {})
    results = {}
    for name, check in targets.items():
        try:
            ok = check()
        except Exception:
            ok = False
        old = previous.get(name, {})
        failures = 0 if ok else old.get("failures", 0) + 1
        alerted = old.get("alerted", False)
        if chat and ((failures >= 2 and not alerted) or (ok and alerted)):
            text = name + (" voltou a responder." if ok else " indisponível em duas verificações consecutivas.")
            if name == "Agentes" and not ok:
                ids = [str(i)[:8] for i in offline_nodes().values_list("pk", flat=True)[:10]]
                text = "Agentes da plataforma sem resposta · " + ", ".join(ids)
            if send_message(chat, "IkaHub · " + text).get("ok"):
                alerted = not ok
        results[name] = dict(ok=ok, failures=failures, alerted=alerted, at=timezone.now())
    cache.set("service:monitor", results, 86400)


def restore_report():
    from pathlib import Path
    try:
        return Path("/var/restore-report/last").read_text(encoding="utf-8")[:200]
    except OSError:
        return ""


def diagnostics():
    from apps.users.models import ServiceMail
    return dict(service_form=PolicyForm(initial=policy()), smtp_ready=settings.EMAIL_READY,
                worker_ready=bool(cache.get("service:worker")), monitor_results=cache.get("service:monitor", {}),
                gateway_probe=bool(os.environ.get("SERVICE_GATEWAY_HEALTH_URL")),
                alerts_ready=bool(alert_chat()),
                mail_pending=ServiceMail.objects.filter(sent_at=None).count(),
                mail_failed=ServiceMail.objects.filter(sent_at=None, due_at=None).count(),
                restore_report=restore_report())

