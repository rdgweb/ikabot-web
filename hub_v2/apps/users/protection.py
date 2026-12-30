"""Login and reauthentication for personal data operations."""
import base64
import ipaddress
import logging
import secrets
import threading
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.core.cache import cache
from django.db import transaction
from django.utils.crypto import salted_hmac

from apps.audit.services import client_ip
from core.encryption import decrypt
from .models import AccountProtection

logger = logging.getLogger(__name__)


def fingerprint(kind, value):
    return salted_hmac("hub." + kind, str(value).strip().casefold(), algorithm="sha256").hexdigest()


def public_ip(ip):
    """Only a public address names a person: loopback and private ones are the hub's own paths and shared by many."""
    try:
        return bool(ip) and ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def limit(key, maximum, seconds):
    if cache.add(key, 1, seconds):
        return False
    try:
        return cache.incr(key) > maximum
    except ValueError:
        return not cache.add(key, 1, seconds)


def current_code(secret, step):
    return TOTP(base64.b32decode(secret), 6, hashes.SHA1(), 30).generate(step * 30).decode()


def consume(protection, code):
    if not protection.encrypted_secret:
        return True
    code = (code or "").strip()
    if not code.isascii() or not code:
        return False
    if len(code) == 6 and code.isdigit():
        secret = decrypt(protection.encrypted_secret)
        now = int(time.time()) // 30
        for step in (now, now - 1, now + 1):
            if step > protection.last_step and secrets.compare_digest(current_code(secret, step), code):
                protection.last_step = step
                return True
    digest = fingerprint("recovery", code)
    if digest in protection.recovery:
        protection.recovery.remove(digest)
        return True
    return False


@transaction.atomic
def verify(user, code):
    item = AccountProtection.objects.select_for_update().filter(user=user).first()
    if not item or not item.encrypted_secret:
        return True
    if not consume(item, code):
        return False
    item.save(update_fields=["last_step", "recovery"])
    return True


def login_target(typed):
    """The person a login names (username, or an e-mail that is exactly one person's), else None."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    typed = (typed or "").strip()
    if not typed:
        return None
    user = User._default_manager.filter(**{User.USERNAME_FIELD: typed}).first()
    if user is None and "@" in typed:
        matches = list(User._default_manager.filter(email__iexact=typed)[:2])
        user = matches[0] if len(matches) == 1 else None
    return user


def _send_lock_mail(email, subject, text, name=""):
    from apps.notifications.mail import send_mail

    try:
        send_mail("IkaHub · " + subject, text, None, [email], name=name, title=subject, label="Segurança", tone="alert")
    except Exception:  # noqa: BLE001 - the lock holds either way
        logger.warning("Could not send the login lock notice", exc_info=True)


def alert_owner(user, *, account_wide, minutes, attempts, ip):
    """One e-mail per lock window and kind, so an attack from many addresses does not flood the owner."""
    from django.conf import settings
    from django.utils import timezone

    if not user or not user.email or not getattr(settings, "EMAIL_READY", False):
        return
    kind = "account" if account_wide else "address"
    if not cache.add(f"auth:mailed:{kind}:{user.pk}", 1, minutes * 60):
        return
    when = timezone.localtime()
    from apps.notifications.mail import person_name

    site = settings.SITE_URL or settings.HUB_PUBLIC_URL
    where = f"\n• IP: {ip}" if public_ip(ip) and not account_wide else ""
    facts = f"• Tentativas: {attempts}\n• Última: {when:%d/%m/%Y às %H:%M}{where}\n• Bloqueio: {minutes} minutos"
    link = f"\n\nRever a segurança da conta:\n{site}/conta/?tab=security" if site else ""
    if account_wide:
        subject = "Muitas tentativas de entrar na sua conta"
        text = (f"Alguém tentou entrar na sua conta, de lugares diferentes, com a senha ou o código errado.\n\n{facts}\n\n"
                f"Por segurança, novos navegadores ficam sem entrar por {minutes} minutos. "
                "Os navegadores onde você já entrou antes continuam funcionando normalmente.\n\n"
                f"Se não foi você, troque a senha e ative a verificação em duas etapas.{link}")
    else:
        subject = "Acesso bloqueado por segurança"
        text = (f"Alguém tentou entrar na sua conta com a senha ou o código errado.\n\n{facts}\n\n"
                f"Esse local ficou sem poder tentar por {minutes} minutos. "
                "Você continua entrando normalmente de outro lugar e dos navegadores onde já entrou antes.\n\n"
                f"Se não foi você, troque a senha e ative a verificação em duas etapas.{link}")
    threading.Thread(target=_send_lock_mail, args=(user.email, subject, text, person_name(user)), daemon=True).start()


# -- known browsers: where the owner already got in keeps working while someone else is locked out ---------------

DEVICE_COOKIE = "ikahub_device"
DEVICE_SALT = "hub.login.device"


def device_value(user) -> str:
    from django.core import signing

    return signing.dumps({"u": user.pk, "h": user.password[-12:]}, salt=DEVICE_SALT)


def known_device(request, user) -> bool:
    """A browser where this person signed in before (and the password has not changed since)."""
    from django.core import signing

    from apps.settings_app.operations import policy

    raw = request.COOKIES.get(DEVICE_COOKIE, "") if request is not None and user is not None else ""
    if not raw:
        return False
    try:
        data = signing.loads(raw, salt=DEVICE_SALT, max_age=policy()["device_days"] * 86400)
    except signing.BadSignature:
        return False
    return data.get("u") == user.pk and data.get("h") == user.password[-12:]


class ProtectedLogin(AuthenticationForm):
    """N-121: wrong tries lock that account from that place (not everywhere); many from all over lock new browsers only."""

    otp = forms.CharField(required=False, max_length=32, label="Código do autenticador ou de recuperação")

    def clean(self):
        from apps.settings_app.operations import policy

        rules = policy()
        attempts, minutes = rules["login_limit"], rules["login_lock_minutes"]
        seconds = minutes * 60
        ip = client_ip(self.request) if self.request else None
        typed = self.cleaned_data.get("username", "")
        target = login_target(typed)
        who = f"user:{target.pk}" if target else fingerprint("login", typed)
        known = known_device(self.request, target)
        place = "device" if known else ("ip:" + ip if public_ip(ip) else "local")
        pair_count, pair_lock = f"auth:login:{who}:{place}", f"auth:lock:{who}:{place}"
        account_count, account_lock = f"auth:acct:{who}", f"auth:acctlock:{who}"
        ip_key = "auth:ip:" + ip if public_ip(ip) and not known else ""
        locked = "Acesso bloqueado por segurança após tentativas erradas. Tente novamente em alguns minutos."
        if cache.get(pair_lock) or (ip_key and cache.get(ip_key + ":lock")) or (not known and cache.get(account_lock)):
            raise forms.ValidationError(locked)
        try:
            data = super().clean()
            if self.get_user() and not verify(self.get_user(), data.get("otp")):
                raise forms.ValidationError("Informe um código válido do autenticador ou de recuperação.")
        except forms.ValidationError:
            lock = False
            if not known and limit(account_count, rules["login_account_limit"] - 1, 3600):
                cache.set(account_lock, 1, 3600)
                cache.delete(account_count)
                alert_owner(target, account_wide=True, minutes=60, attempts=rules["login_account_limit"], ip=ip)
                lock = True
            if limit(pair_count, attempts - 1, seconds):
                cache.set(pair_lock, 1, seconds)
                cache.delete(pair_count)
                if not lock:
                    alert_owner(target, account_wide=False, minutes=minutes, attempts=attempts, ip=ip)
                if ip_key and limit(ip_key, 2, seconds):     # the third account locked from one address locks it
                    cache.set(ip_key + ":lock", 1, seconds)
                lock = True
            if lock:
                raise forms.ValidationError(locked)
            raise
        cache.delete(pair_count)
        return data


class ProtectedLoginView(LoginView):
    """Marks the browser as known after a good login (the session itself is unchanged)."""

    authentication_form = ProtectedLogin
    template_name = "registration/login.html"

    def form_valid(self, form):
        from django.conf import settings

        from apps.settings_app.operations import policy

        response = super().form_valid(form)
        response.set_cookie(DEVICE_COOKIE, device_value(form.get_user()), max_age=policy()["device_days"] * 86400,
                            httponly=True, secure=getattr(settings, "SESSION_COOKIE_SECURE", False), samesite="Lax")
        return response


class ProtectedAdminLogin(ProtectedLogin, AdminAuthenticationForm):
    pass

