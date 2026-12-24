"""N-121. Explicit export fields, scoped to the request. Never dump model dictionaries."""
import base64
import json
import secrets
from datetime import timedelta
from tempfile import TemporaryFile
from zipfile import ZipFile, ZIP_DEFLATED

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from apps.access_control.models import AccessMode
from apps.access_control.policy import allowed
from apps.audit.services import record
from apps.orgs.models import Membership
from core.encryption import encrypt
from .account_services import profile_for
from .models import AccountProtection, UserSession
from .protection import consume, fingerprint, limit, verify
from .session_services import revoke_others


def personal(user):
    profile = profile_for(user)
    yield "perfil", [dict(username=user.username, first_name=user.first_name, last_name=user.last_name,
                          email=user.email, date_joined=user.date_joined, last_login=user.last_login,
                          display_name=profile.display_name, email_verified=profile.email_is_verified(),
                          compact_tables=profile.compact_tables, reduced_motion=profile.reduced_motion,
                          hide_private=profile.hide_private, theme=profile.theme,
                          avatar_base64=base64.b64encode(profile.avatar).decode() if profile.avatar else None)]
    yield "vinculos", Membership._base_manager.filter(user=user).values("organization__name", "role")
    yield "sessoes", UserSession.objects.filter(user=user).values(
        "device", "ip", "last_seen_at", "expires_at", "revoked_at").iterator()
    yield "termos", user.terms_acceptances.values("version", "accepted_at", "ip", "user_agent").iterator()
    from apps.notifications.models import NotificationPreference
    yield "preferencias_notificacoes", NotificationPreference.objects.filter(user=user).values("data", "updated_at")
    yield "notificacoes", user.notifications.values("title", "kind", "created_at", "read_at").iterator()


def cities(org):
    from apps.game.models import AccountSnapshot
    for snapshot in AccountSnapshot.objects.filter(account__organization=org).iterator(chunk_size=50):
        data = snapshot.cities
        values = data.items() if isinstance(data, dict) else enumerate(data or [])
        for key, city in values:
            if isinstance(city, dict):
                yield {"id": city.get("id", key), "game_account": snapshot.game_account_id,
                       **{field: city[field] for field in ("name", "islandId", "x", "y", "level") if field in city}}


def organizational(org):
    from apps.accounts.models import Account, GameAccount, Node
    from apps.jobs.models import Job
    from apps.profiles.models import Preset, Profile
    yield "organizacao", [dict(id=org.pk, name=org.name)]
    yield "lobbies", Account.objects.filter(organization=org).values("id", "label").iterator()
    yield "personagens", GameAccount.objects.filter(account__organization=org).values(
        "id", "name", "account_id", "server_id").iterator()
    yield "cidades", cities(org)
    yield "nos", Node.objects.filter(organization=org).values("id", "name", "active", "platform_managed").iterator()
    yield "presets", Preset.objects.filter(organization=org).values("id", "name", "catalog_category").iterator()
    yield "perfis", Profile.objects.filter(organization=org).values("name", "action_code", "enabled", "timeout_sec").iterator()
    yield "jobs", Job.objects.filter(account__organization=org).order_by("pk").values(
        "id", "account_id", "game_account_id", "action_code", "status", "created_at", "finished_at").iterator()


def download(parts, filename):
    file = TemporaryFile()
    try:
        with ZipFile(file, "w", ZIP_DEFLATED) as archive:
            for name, rows in parts:
                with archive.open(name + ".json", "w", force_zip64=True) as entry:
                    entry.write(b"[")
                    for i, row in enumerate(rows):
                        if i:
                            entry.write(b",")
                        entry.write(json.dumps(row, cls=DjangoJSONEncoder, ensure_ascii=False).encode())
                    entry.write(b"]")
        file.seek(0)
        return FileResponse(file, as_attachment=True, filename=filename + ".zip")
    except Exception:
        file.close()
        raise


def blocked(user):
    from apps.settings_app.models import RetentionRun
    if RetentionRun.objects.filter(user=user).exists():
        return "Há registros de manutenção protegidos. Solicite a revisão pelo suporte."
    if user.is_superuser or user.is_staff:
        return "Transfira a administração da plataforma e remova os privilégios antes de encerrar a conta."
    owners = Membership._base_manager.select_for_update().filter(user=user, role=Membership.OWNER)
    for org_id in owners.order_by("organization_id").values_list("organization_id", flat=True):
        custom = AccessMode.objects.filter(scope_key=str(org_id)).values("user_id")
        other = Membership._base_manager.select_for_update().filter(
            organization_id=org_id, role=Membership.OWNER, user__is_active=True
        ).exclude(user=user).exclude(user_id__in=custom)
        if not other.exists():
            return "Você é o único dono da organização. Passe a responsabilidade a outro dono ou peça ao suporte a exclusão da organização."
    return ""


@transaction.atomic
def erase_due(user_id):
    user = get_user_model().objects.select_for_update().filter(pk=user_id).first()
    if not user:
        return
    item = AccountProtection.objects.select_for_update().filter(user=user, erase_after__lte=timezone.now()).first()
    if not item:
        return
    if blocked(user):
        item.erase_after = None
        item.save(update_fields=["erase_after"])
        record("privacy.blocked", target_label=str(user_id))
        return
    accepted = [{"version": row.version, "accepted_at": row.accepted_at.isoformat(), "ip": row.ip, "browser": row.user_agent}
                for row in user.terms_acceptances.all()[:10]]
    user.delete()
    record("privacy.erased", target_label=str(user_id), details={"termos": accepted})      # N-122: kept with the activity log


@sensitive_post_parameters("password", "otp")
@never_cache
@login_required
@require_POST
def manage(request):
    action = request.POST.get("action")
    user = request.user
    target = "/conta/?tab=" + ("security" if action in ("setup", "enable", "disable") else "privacy")
    org = getattr(request, "organization", None)
    if action == "organization":
        if (not org or request.POST.get("organization") != str(org.pk) or
                not allowed(user, "organization.organization.manage", org)):
            raise Http404
        target = "/organizacao/"
    if (limit(f"auth:sensitive:{user.pk}", 10, 900) or
            not user.check_password(request.POST.get("password", "")) or
            not verify(user, request.POST.get("otp", ""))):
        messages.error(request, "Confira a senha e o código. Após dez tentativas, aguarde 15 minutos.")
        return redirect(target)
    if action in ("organization", "personal"):
        organization = org if action == "organization" else None
        record("privacy.export_requested", user=user, organization=organization, details={"scope": action})
        response = download(organizational(org) if organization else personal(user),
                            "organizacao" if organization else "meus-dados")
        record("privacy.export_ready", user=user, organization=organization, details={"scope": action})
        return response
    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=user.pk)
        item, _ = AccountProtection.objects.select_for_update().get_or_create(user=user)
        if action == "setup" and not item.encrypted_secret:
            secret = base64.b32encode(secrets.token_bytes(20)).decode()
            request.session["otp_setup"] = [user.pk, secret, timezone.now().timestamp() + 600]
            return render(request, "orgs/protection.html", {"secret": secret})
        if action == "enable" and not item.encrypted_secret:
            uid, secret, expires = request.session.get("otp_setup", [None, "", 0])
            if uid != user.pk or timezone.now().timestamp() >= expires:
                messages.error(request, "Configuração expirada. Comece novamente.")
                return redirect(target)
            item.encrypted_secret = encrypt(secret)
            item.last_step = -1
            if not consume(item, request.POST.get("otp")):
                return render(request, "orgs/protection.html", {"secret": secret, "invalid": True})
            request.session.pop("otp_setup", None)
            codes = [secrets.token_hex(8) for _ in range(8)]
            item.recovery = [fingerprint("recovery", code) for code in codes]
            item.save()
            revoke_others(request, "2fa")
            record("user.otp_enabled", user=user)
            return render(request, "orgs/protection.html", {"codes": codes})
        if action == "disable" and item.encrypted_secret:
            item.encrypted_secret = ""
            item.recovery = []
            request.session.pop("otp_setup", None)
            revoke_others(request, "2fa")
            record("user.otp_disabled", user=user)
            messages.success(request, "Verificação em duas etapas desativada.")
        elif action == "erase" and not item.erase_after and request.POST.get("confirm") == "EXCLUIR":
            reason = blocked(user)
            if reason:
                messages.error(request, reason)
                return redirect(target)
            from apps.settings_app.operations import policy
            days = policy()["grace_days"]
            item.erase_after = timezone.now() + timedelta(days=days)
            record("privacy.requested", user=user, details={"days": days})
            messages.success(request, "Exclusão agendada. Você pode cancelar nesta página antes do prazo.")
        elif action == "cancel" and item.erase_after:
            item.erase_after = None
            record("privacy.canceled", user=user)
            messages.success(request, "Exclusão cancelada.")
        else:
            messages.error(request, "Confira a operação e a confirmação.")
            return redirect(target)
        item.save()
    return redirect(target)

