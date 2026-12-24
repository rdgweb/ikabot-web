"""Organization helpers (N-106, stage 1).

Until signing up exists, everything the hub creates belongs to the default organization: the
root models take default_organization_id() as their default, so no creation path has to change.
"""
from __future__ import annotations

DEFAULT_SLUG = "principal"
DEFAULT_NAME = "Principal"


def default_organization():
    from .models import Organization

    organization = Organization.objects.filter(slug=DEFAULT_SLUG).first()
    if organization is None:
        organization, _ = Organization.objects.get_or_create(slug=DEFAULT_SLUG, defaults={"name": DEFAULT_NAME})
    return organization


def default_organization_id():
    """Default of the organization column of the root models: the organization of the request
    (stage 3a), or the default one for what the platform creates by itself (agent, commands)."""
    from .scope import current_organization

    organization = current_organization()
    return organization.pk if organization is not None else default_organization().pk


def role_for(user) -> str:
    """Default for legacy creation; ordinary users need an explicit role to operate."""
    from .models import Membership

    from core.access import platform_admin
    if platform_admin(user):
        return Membership.OWNER
    return Membership.VIEWER  # explicit membership/assignment is required to operate


def ensure_membership(user):
    from .models import Membership

    membership, _ = Membership.objects.get_or_create(
        organization=default_organization(), user=user, defaults={"role": role_for(user)},
    )
    return membership


def preferences_of(organization):
    """The organization's own choices (created empty: everything follows the platform)."""
    from .models import OrganizationPreferences

    if organization is None:
        return None
    preferences, _ = OrganizationPreferences.objects.get_or_create(organization=organization)
    return preferences


def captcha_goes_to_telegram(organization, platform_config) -> bool:
    """After the automatic solver failed: send the captcha to the organization's chat?"""
    preferences = preferences_of(organization)
    choice = preferences.captcha_telegram if preferences else ""
    if choice == "on":
        return True
    if choice == "off":
        return False
    return platform_config.solve_method == "telegram" or platform_config.fallback_method == "telegram"


TERMS_VERSION = "beta-2026-12-24"    # N-122/N-239: platform agent and proxies, first charge, what is kept and deleted
INVITE_DAYS = 7


def create_invite(*, email: str, organization_name: str, created_by) -> tuple[object, str]:
    """A one-use invitation; returns it and the link token (shown once, kept only as a hash)."""
    import secrets
    from datetime import timedelta

    from django.utils import timezone

    from core.auth.tokens import hash_agent_token

    from .models import Invite

    token = secrets.token_urlsafe(32)
    invite = Invite.objects.create(
        email=email.strip().lower(), organization_name=organization_name.strip(), token_hash=hash_agent_token(token),
        created_by=created_by if getattr(created_by, "pk", None) else None,
        expires_at=timezone.now() + timedelta(days=INVITE_DAYS),
    )
    return invite, token


def find_invite(token: str):
    """The invitation behind a link, if it is still usable."""
    from django.utils import timezone

    from core.auth.tokens import hash_agent_token

    from .models import Invite

    if not token or len(token) > 100:
        return None
    invite = Invite.objects.filter(token_hash=hash_agent_token(token)).first()
    if invite is None or invite.used_at is not None or invite.expires_at <= timezone.now():
        return None
    return invite


def accept_invite(invite, *, username: str, password: str, ip=None, user_agent: str = ""):
    """Create the person, their own organization (they own it) and the record of the accepted terms."""
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from django.utils import timezone

    from .models import Invite, TermsAcceptance

    User = get_user_model()
    with transaction.atomic():
        from apps.users.account_services import email_lock, ensure_email_available, normalized_email
        from django.core.exceptions import ValidationError
        email_lock()
        invite = Invite.objects.select_for_update().get(pk=invite.pk)
        if invite.used_at is not None or invite.expires_at <= timezone.now():
            raise ValidationError("Este convite já foi usado ou expirou.")
        ensure_email_available(normalized_email(invite.email))
        user = User(username=username, email=invite.email)
        user.set_password(password)
        user._own_organization = True
        user.save()
        if invite.role and invite.organization_id:
            from .models import Membership

            organization = invite.organization                # N-126: joins the organization that invited
            Membership.objects.create(organization=organization, user=user, role=invite.role)
        else:
            organization = own_organization(user, invite.organization_name, ip=ip)
        TermsAcceptance.objects.create(user=user, version=TERMS_VERSION, ip=ip, user_agent=(user_agent or "")[:200])
        invite.used_at = timezone.now()
        invite.used_by = user
        invite.organization = organization
        invite.save(update_fields=["used_at", "used_by", "organization", "updated_at"])
    return user, organization


def own_organization(user, name: str, ip=None):
    """A new organization owned by this person (invitation or open sign-up)."""
    import secrets

    from django.utils.text import slugify

    from .models import Membership, Organization

    name = (name or "").strip()[:120] or user.get_username()
    base = slugify(name)[:40] or "organizacao"
    slug = base
    while Organization.objects.filter(slug=slug).exists():
        slug = f"{base}-{secrets.token_hex(3)}"
    organization = Organization.objects.create(name=name, slug=slug)
    Membership.objects.create(organization=organization, user=user, role=Membership.OWNER)
    from apps.billing.service_mail import check_trial
    if ip is None:                               # the sign-up's address, kept with the accepted terms
        ip = user.terms_acceptances.order_by("-accepted_at").values_list("ip", flat=True).first()
    check_trial(organization, user.email, ip)
    return organization


# --- Open sign-up (N-125): the account only works after the e-mail is confirmed ---------------

SIGNUP_SALT = "ikahub.signup"
SIGNUP_MAX_AGE = 48 * 3600


def signup_available() -> bool:
    from django.conf import settings

    return bool(settings.SIGNUP_OPEN and settings.EMAIL_READY)


def register(*, email: str, username: str, password: str, organization_name: str, ip=None, user_agent: str = ""):
    """An inactive person with the accepted terms; the organization comes with the confirmation."""
    from django.contrib.auth import get_user_model
    from django.db import transaction

    from .models import TermsAcceptance

    User = get_user_model()
    with transaction.atomic():
        from apps.users.account_services import email_lock, ensure_email_available, normalized_email, profile_for
        email_lock()
        email = normalized_email(email)
        ensure_email_available(email)
        user = User(username=username, email=email, is_active=False)
        user.set_password(password)
        user._own_organization = True
        user.save()
        profile = profile_for(user)
        profile.signup_organization = (organization_name or "")[:120]
        profile.signup_pending = True
        profile.save(update_fields=["signup_organization", "signup_pending", "updated_at"])
        TermsAcceptance.objects.create(user=user, version=TERMS_VERSION, ip=ip, user_agent=(user_agent or "")[:200])
    return user


def signup_token(user, organization_name: str, lang: str) -> str:
    from django.core import signing

    from apps.users.account_services import profile_for
    profile = profile_for(user)
    if lang in ("pt", "en") and profile.signup_language != lang:
        profile.signup_language = lang
        profile.save(update_fields=["signup_language", "updated_at"])
    return signing.dumps({"u": user.pk, "o": (organization_name or "")[:120], "l": lang,
                          "h": user.password[-12:], "e": user.email.lower(), "g": profile.email_generation}, salt=SIGNUP_SALT)


def confirm_signup(token: str):
    """(user, organization, lang) for a good link — once; None when expired, forged or used."""
    from django.contrib.auth import get_user_model
    from django.core import signing
    from django.core.exceptions import ValidationError
    from django.db import transaction

    try:
        data = signing.loads(token, salt=SIGNUP_SALT, max_age=SIGNUP_MAX_AGE)
    except signing.BadSignature:
        return None
    User = get_user_model()
    with transaction.atomic():
        from apps.users.account_services import email_lock, ensure_email_available, mark_verified, profile_for
        email_lock()
        user = User.objects.select_for_update().filter(pk=data.get("u")).first()
        if user is None or user.is_active or user.password[-12:] != data.get("h"):
            return None
        profile = profile_for(user)
        if not profile.signup_pending or user.last_login is not None or user.memberships.exists():
            return None
        bound_email = "e" in data and "g" in data
        if bound_email:
            if user.email.lower() != data.get("e") or profile.email_generation != data.get("g"):
                return None
        elif "e" in data or "g" in data or profile.email_generation != 0:
            return None
        try:
            ensure_email_available(user.email, user)
        except ValidationError:
            return None
        user.is_active = True
        user.save(update_fields=["is_active"])
        organization = own_organization(user, data.get("o") or "")
        if bound_email:
            mark_verified(user)
        else:
            # Preserve valid legacy activation links and their organization name, without
            # claiming they prove the current email address (which the old token did not bind).
            profile.signup_pending = False
            profile.save(update_fields=["signup_pending", "updated_at"])
    return user, organization, data.get("l") or "pt"


def create_member_invite(*, organization, email: str, role: str, created_by):
    """N-126: the owner brings someone into the organization (one use, 7 days). Returns (invite, token)."""
    import secrets
    from datetime import timedelta

    from django.utils import timezone

    from core.auth.tokens import hash_agent_token

    from .models import Invite, Membership

    if role not in (Membership.OWNER, Membership.OPERATOR, Membership.VIEWER):
        raise ValueError(role)
    token = secrets.token_urlsafe(32)
    invite = Invite.objects.create(
        email=email.strip().lower(), organization_name=organization.name, organization=organization, role=role,
        token_hash=hash_agent_token(token), created_by=created_by, expires_at=timezone.now() + timedelta(days=7),
    )
    return invite, token


def role_of(user, organization) -> str:
    if user is None or organization is None or not getattr(user, "is_authenticated", False):
        return ""
    from core.access import organization_role
    return organization_role(user, organization)
