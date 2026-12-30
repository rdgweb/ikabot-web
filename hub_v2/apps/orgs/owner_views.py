"""Minha organização and Minha conta (N-126): what the owner manages, and what each person sets for themselves."""
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404
from django.shortcuts import redirect
from django.utils import timezone
from django.views.generic import TemplateView

from .models import Invite, Membership
from .services import create_member_invite, role_of
from django.db import transaction
from apps.access_control.policy import allowed
from apps.billing.quotas import plan_lock


class OrgPage(LoginRequiredMixin, TemplateView):
    """A page of Minha organização: the tabs, the person's role, only with an organization."""

    tab = ""

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request, "organization", None) is None:
            raise Http404()
        return super().dispatch(request, *args, **kwargs)

    @property
    def role(self) -> str:
        if self.request.user.is_superuser:
            return Membership.OWNER
        return role_of(self.request.user, self.request.organization)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update({"organization": self.request.organization, "tab": self.tab, "role": self.role,
                    "is_owner": allowed(self.request.user, "organization.organization.manage", self.request.organization),
                    "can_run": allowed(self.request.user, "organization.accounts.manage", self.request.organization)})
        return ctx


ICONS = {"usuarios": "bi-person", "nos": "bi-hdd-network", "contas": "bi-person-badge", "plano": "bi-credit-card",
         "acesso": "bi-box-arrow-in-right", "jobs": "bi-list-task", "proxy": "bi-shield-lock", "telegram": "bi-telegram"}


def _recent(organization, limit: int = 5) -> list[dict]:
    """N-207: the organization's latest activity (the audit log), for the overview."""
    from apps.audit.models import AuditEvent
    from apps.audit.services import ACTIONS

    rows = []
    for e in AuditEvent.objects.filter(organization=organization).exclude(category="acesso").order_by("-created_at")[:limit]:
        rows.append({"title": ACTIONS.get(e.action, ("", e.action))[1], "who": e.actor_label or "sistema",
                     "what": e.target_label, "when": e.created_at, "icon": ICONS.get(e.category, "bi-dot")})
    return rows


class OverviewView(OrgPage):
    """GET/POST /organizacao/ — the organization at a glance; the owner renames it."""

    template_name = "orgs/overview.html"
    tab = "overview"

    def get_context_data(self, **kwargs):
        from apps.accounts.models import Account, Node
        from apps.billing import plans
        from apps.billing.services import account_for, active_subaccounts, state_of

        ctx = super().get_context_data(**kwargs)
        organization = self.request.organization
        account = account_for(organization)
        nodes = list(Node.objects.all())
        ctx.update({
            "plan": state_of(account), "plan_account": account,
            "plan_price": plans.brl(account.price) if account.price else "",
            "active": active_subaccounts(organization),
            "accounts": Account.objects.count(),
            "nodes": len(nodes), "online": sum(1 for node in nodes if node.is_online),
            "members": Membership.objects.filter(organization=organization).count(),
            "recent": _recent(organization),
        })
        return ctx

    def post(self, request):
        from apps.audit.services import record

        if not allowed(request.user, "organization.organization.manage", request.organization):
            raise Http404()
        name = (request.POST.get("name") or "").strip()[:120]
        if name:
            organization = request.organization
            old = organization.name
            organization.name = name
            organization.save(update_fields=["name", "updated_at"])
            record("organization.renamed", target=organization, target_label=f"{old} → {name}")
            messages.success(request, "Nome salvo.")
        return redirect("orgs:overview")


class SubaccountsView(OrgPage):
    """GET/POST /organizacao/subcontas/ — which sub-accounts work, within what the plan covers."""

    template_name = "orgs/subaccounts.html"
    tab = "subaccounts"

    def get_context_data(self, **kwargs):
        from apps.accounts.models import Account
        from apps.accounts.services.claim import state as claim_state
        from apps.billing.services import active_subaccounts, state_for

        ctx = super().get_context_data(**kwargs)
        groups = []
        for account in Account.objects.prefetch_related("game_accounts").order_by("label"):
            worlds = sorted(account.game_accounts.all(), key=lambda ga: (ga.server_language, ga.server_number, ga.name))
            groups.append({"account": account, "worlds": worlds, "held": claim_state(account) if any(ga.in_use_elsewhere for ga in worlds) else None})
        state = state_for(self.request.organization)
        ctx.update({"groups": groups, "active": active_subaccounts(self.request.organization), "limit": state.limit,
                    "now": timezone.now()})
        return ctx

    def post(self, request):
        from apps.accounts.models import GameAccount
        from apps.audit.services import record
        from apps.accounts.services.discover_service import HELD_TEXT, may_turn_on
        from apps.billing.services import limit_message, room_for

        if not allowed(request.user, "organization.accounts.manage", request.organization):
            raise Http404()
        if request.POST.get("rest_world"):
            return self._save_rest(request)
        if request.POST.get("claim_account"):
            return self._ask_owner(request)
        world = GameAccount.objects.select_related("account").filter(pk=request.POST.get("world")).first()
        if world is None:
            raise Http404()
        if not world.active:
            if world.blocked:
                messages.error(request, "Esta subconta está bloqueada pela Gameforge.")
                return redirect("orgs:subaccounts")
            if not may_turn_on(world.account):
                messages.error(request, HELD_TEXT)
                return redirect("orgs:subaccounts")
        with transaction.atomic():
            if not world.active and world.account.active:
                plan_lock(request.organization)          # N-301: two clicks for the last room of the plan
                if not room_for(request.organization, 1):
                    messages.error(request, limit_message(request.organization))
                    return redirect("orgs:subaccounts")
            world.active = not world.active
            world.save(update_fields=["active", "updated_at"])
        if world.active:
            from apps.accounts.services.first_read import ask

            ask([world])                                 # N-425: only when it was never read
        record("gameaccount.updated", target=world, target_label=f"{world.name or world.server_id}: {'ativa' if world.active else 'pausada'}")
        return redirect("orgs:subaccounts")

    @staticmethod
    def _ask_owner(request):
        """N-409: the confirmation e-mail to the owner of a lobby that already works in another registration."""
        from django.conf import settings

        from apps.accounts.models import Account
        from apps.accounts.services.claim import send
        from apps.audit.services import record

        account = Account.objects.filter(pk=request.POST.get("claim_account")).first()
        if account is None:
            raise Http404()
        base = settings.SITE_URL or getattr(settings, "HUB_PUBLIC_URL", "") or request.build_absolute_uri("/").rstrip("/")
        sent, text = send(account, request.user, base)
        (messages.success if sent else messages.error)(request, text)
        if sent:
            record("account.claim_sent", target=account, target_label=account.label)
        return redirect("orgs:subaccounts")

    @staticmethod
    def _save_rest(request):
        """N-361: the random rest of one sub-account -- on/off, every how many hours, for how many hours."""
        from apps.accounts.models import GameAccount
        from apps.accounts.services.rest import configure
        from apps.audit.services import record

        world = GameAccount.objects.filter(pk=request.POST.get("rest_world")).first()
        if world is None:
            raise Http404()

        def hours(name, default):
            try:
                return int(str(request.POST.get(name) or "").strip())
            except ValueError:
                return default

        enabled = request.POST.get("rest_enabled") == "1"
        configure(world, enabled=enabled,
                  every=(hours("every_min", world.rest_every_min_hours), hours("every_max", world.rest_every_max_hours)),
                  length=(hours("length_min", world.rest_length_min_hours), hours("length_max", world.rest_length_max_hours)),
                  by=getattr(request.user, "username", "") or "usuário")
        label = (f"descanso a cada {world.rest_every_min_hours}-{world.rest_every_max_hours} h, "
                 f"por {world.rest_length_min_hours}-{world.rest_length_max_hours} h") if enabled else "sem descanso"
        record("gameaccount.updated", target=world, target_label=f"{world.name or world.server_id}: {label}")
        messages.success(request, f"{world.name or world.server_id}: {label}.")
        return redirect("orgs:subaccounts")


class MembersView(OrgPage):
    """GET/POST /organizacao/membros/ — who is in, with which role; the owner invites and removes."""

    template_name = "orgs/members.html"
    tab = "members"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        organization = self.request.organization
        ctx.update({
            "members": Membership.objects.filter(organization=organization).select_related("user").order_by("role", "user__username"),
            "pending": Invite.objects.filter(organization=organization, used_at__isnull=True, expires_at__gt=timezone.now())
                                     .exclude(role=""),
            "roles": Membership.ROLE_CHOICES, "new_link": self.request.session.pop("member-invite-link", ""),
            "email_ready": settings.EMAIL_READY,
        })
        return ctx

    @transaction.atomic
    def post(self, request):
        from apps.audit.services import record
        from apps.access_control.services import lock
        lock()
        from django.contrib.auth import get_user_model
        request.user = get_user_model().objects.get(pk=request.user.pk)
        if not request.user.is_active:
            raise Http404()

        if self.role != Membership.OWNER:
            raise Http404()
        organization = request.organization
        action = request.POST.get("action")
        valid_roles = {code for code, _label in Membership.ROLE_CHOICES}
        if action == "invite":
            email = (request.POST.get("email") or "").strip().lower()
            role = request.POST.get("role") or Membership.OPERATOR
            try:
                validate_email(email)
            except ValidationError:
                messages.error(request, "Informe um e-mail válido.")
                return redirect("orgs:members")
            if role not in valid_roles:
                return redirect("orgs:members")
            if get_user_model().objects.filter(email__iexact=email).exists():
                messages.error(request, "Este e-mail já tem conta no IkaHub. Por enquanto cada pessoa fica em uma organização só.")
                return redirect("orgs:members")
            invite, token = create_member_invite(organization=organization, email=email, role=role, created_by=request.user)
            link = (settings.SITE_URL or settings.HUB_PUBLIC_URL or request.build_absolute_uri("/").rstrip("/")) + f"/convite/{token}/"
            sent = _send_invite(request, organization, email, link)
            request.session["member-invite-link"] = "" if sent else link
            record("member.invited", target=invite, target_label=f"{email} · {dict(Membership.ROLE_CHOICES)[role]}")
            messages.success(request, f"Convite enviado para {email}." if sent else "Convite criado. Copie o link abaixo e envie.")
        elif action == "role":
            member = Membership.objects.filter(organization=organization, pk=request.POST.get("member")).select_related("user").first()
            role = request.POST.get("role")
            if member and role in valid_roles and not _last_owner(member, role):
                member.role = role
                member.save(update_fields=["role", "updated_at"])
                record("membership.changed", target=member.user, target_label=f"{member.user.get_username()}: {member.get_role_display()}")
            elif member:
                messages.error(request, "A organização precisa de pelo menos um dono.")
        elif action == "remove":
            member = Membership.objects.filter(organization=organization, pk=request.POST.get("member")).select_related("user").first()
            if member and member.user_id != request.user.pk and not _last_owner(member, ""):
                user = member.user
                member.delete()
                if not user.memberships.exists():
                    user.is_active = False                    # without an organization the account has nothing to open
                    user.save(update_fields=["is_active"])
                record("member.removed", target=user, target_label=user.get_username())
                messages.success(request, f"{user.get_username()} saiu da organização.")
        elif action == "cancel":
            Invite.objects.filter(organization=organization, pk=request.POST.get("invite"), used_at__isnull=True).update(expires_at=timezone.now())
        return redirect("orgs:members")


def _last_owner(member, new_role: str) -> bool:
    """Would this change leave the organization without an owner?"""
    from apps.access_control.services import _is_owner, _owner_exists
    from apps.access_control.models import AccessMode
    if AccessMode.objects.filter(user=member.user, scope_key=str(member.organization_id)).exists() and new_role:
        # Legacy role controls must not misrepresent or override custom grants.
        return True
    if not _is_owner(member.user, member.organization) or new_role == Membership.OWNER:
        return False
    return not _owner_exists(member.organization, member.user)


def _send_invite(request, organization, email: str, link: str) -> bool:
    if not settings.EMAIL_READY:
        return False
    from apps.notifications.mail import one_line, person_name, send_mail

    who, team = one_line(person_name(request.user)), one_line(organization.name)
    body = (f"{who} convidou você para a organização {team} no IkaHub.\n\n"
            f"• Organização: {team}\n• Convite de: {who}\n"
            f"• Vale até: {timezone.localtime(timezone.now() + timedelta(days=7)):%d/%m/%Y}\n\n"
            f"Entrar na organização:\n{link}\n\nO link funciona uma vez.")
    try:
        send_mail(f"Convite para {team} no IkaHub", body, None, [email], title=f"{who} convidou você",
                  label="Convite", organization=team, site=link.split("/convite/")[0])
        return True
    except Exception:  # noqa: BLE001 - the link is shown instead
        return False



# Stable import for extensions that referenced the previous location.
from apps.users.account_views import AccountView  # noqa: E402,F401
