"""
Root URL configuration for hub_v2.
"""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.defaults import page_not_found, server_error

from apps.users.privacy import manage as privacy_manage
from apps.users.protection import ProtectedAdminLogin, ProtectedLoginView
from apps.settings_app.operations import PolicyView, probe

admin.site.login_form = ProtectedAdminLogin
admin.site.login_template = "registration/login.html"

from .views import ApiDocsView, AuthenticatedSchemaView, HtmxLogoutView


# Custom error handlers
handler404 = "config.views.custom_404"
handler500 = "config.views.custom_500"

from apps.accounts.views.claim import ClaimConfirmView  # noqa: E402
from apps.orgs.invite_views import InviteAcceptView, InviteManageView  # noqa: E402
from apps.orgs.terms import AcceptTermsView  # noqa: E402
from apps.orgs.system_views import OrganizationsView, OrganizationView  # noqa: E402
from apps.website import views as site_views  # noqa: E402
from apps.billing import views as billing_views  # noqa: E402
from apps.website import password as site_password  # noqa: E402
from apps.users.account_views import AccountView, AccountAvatarView, EmailConfirmView, PrivacyToggleView, SignupResendView  # noqa: E402
from core import pwa  # noqa: E402

urlpatterns = [
    # Django admin
    path("django-admin/", admin.site.urls),
    # Authentication
    # N-323: the hub as an installable app
    path("manifest.webmanifest", pwa.manifest, name="pwa-manifest"),
    path("sw.js", pwa.service_worker, name="pwa-service-worker"),
    path("conta/dados/", privacy_manage, name="privacy-manage"),
    path("termos/aceitar/", AcceptTermsView.as_view(), name="terms-accept"),   # N-122
    path("settings/servico/", PolicyView.as_view(), name="service-policy"),
    path("health/<str:component>/", probe, name="service-probe"),
    path("login/", ProtectedLoginView.as_view(), name="login"),
    path("logout/", HtmxLogoutView.as_view(), name="logout"),
    # N-125: forgot my password, by e-mail
    path("senha/esqueci/", site_password.ResetRequestView.as_view(), name="password-reset"),
    path("senha/enviado/", site_password.ResetSentView.as_view(), name="password-reset-sent"),
    path("senha/nova/<uidb64>/<token>/", site_password.ResetConfirmView.as_view(), name="password-reset-confirm"),
    path("senha/pronto/", site_password.ResetDoneView.as_view(), name="password-reset-done"),
    # API documentation
    path("api/schema/", AuthenticatedSchemaView.as_view(), name="api-schema"),
    path("api/docs/", ApiDocsView.as_view(), name="api-docs"),
    # --- Operational ---
    path("", include("apps.dashboard.urls")),
    path("jobs/", include("apps.jobs.urls")),
    path("game/control/", include("apps.manual_control.urls")),
    path("game/", include("apps.game.urls")),
    path("intel/", include("apps.worldintel.urls")),
    path("market/", include("apps.market.urls")),
    path("generais/", include("apps.generals_bank.urls")),
    path("pirataria/", include("apps.piracy.urls")),
    path("diplomacy/", include("apps.diplomacy.urls")),
    path("espionage/", include("apps.espionage.urls")),
    path("combat/", include("apps.combat.urls")),
    # --- Admin ---
    path("accounts/", include("apps.accounts.urls")),
    path("profiles/", include("apps.profiles.urls")),
    path("proxy/", include("apps.proxy.urls")),
    path("telegram/", include("apps.telegram.urls")),
    path("captcha/", include("apps.captcha.urls")),
    path("settings/", include("apps.settings_app.urls")),
    path("users/", include("apps.users.urls")),
    path("notes/", include("apps.notes.urls")),
    path("atividades/", include("apps.audit.urls")),
    path("suporte/", include("apps.support.urls")),
    path("organizacao/plano/", include("apps.billing.urls")),
    path("conta/", AccountView.as_view(), name="account"),
    path("conta/avatar/", AccountAvatarView.as_view(), name="account-avatar"),
    path("conta/privacidade/", PrivacyToggleView.as_view(), name="account-privacy"),
    path("conta/email/confirmar/<str:token>/", EmailConfirmView.as_view(), name="account-email-confirm"),
    path("conta/cadastro/reenviar/", SignupResendView.as_view(), name="signup-resend"),
    path("organizacao/", include("apps.orgs.urls")),
    # N-106: beta by invitation (terms and the invitation link are public; the list is the team's)
    path("termos/", site_views.old_terms, name="terms"),
    path("confirmar-conta/<str:token>/", ClaimConfirmView.as_view(), name="account-claim"),   # N-409
    path("convite/<str:token>/", InviteAcceptView.as_view(), name="invite-accept"),
    path("users/convites/", InviteManageView.as_view(), name="invites"),
    # N-207 / N-235: the bell at the top, the notices page and the preferences
    path("avisos/", include("apps.notifications.urls")),
    path("", include("apps.service_status.urls")),
    # N-203: the system's administrator over every organization
    path("sistema/organizacoes/", OrganizationsView.as_view(), name="system-organizations"),
    path("sistema/organizacoes/<uuid:pk>/", OrganizationView.as_view(), name="system-organization"),
    path("telemetry/", include("apps.telemetry.urls")),
    # N-119: public site (sales, pricing, FAQ, legal) in pt and en, robots, sitemap, visit statistics
    path("", include("apps.website.urls")),
    # --- Billing: Asaas notices (N-124) ---
    path("api/billing/asaas/", billing_views.asaas_webhook, name="asaas-webhook"),
    # --- Telegram Webhook API ---
    path("api/telegram/", include("apps.telegram.api_urls")),
    # --- Agent API ---
    path("api/agent/", include("apps.accounts.api_urls", namespace="agent-accounts")),
    path("api/agent/", include("apps.jobs.api_urls", namespace="agent-jobs")),
    path("api/agent/", include("apps.game.api_urls", namespace="agent-game")),
    path("api/agent/", include("apps.worldintel.api_urls", namespace="agent-worldintel")),
    path("api/agent/", include("apps.telegram.api.agent_urls", namespace="agent-telegram")),
    path("api/agent/", include("apps.market.api_urls", namespace="agent-market")),
    path("api/agent/", include("apps.generals_bank.api_urls", namespace="agent-generals-bank")),
    path("api/agent/", include("apps.piracy.api_urls", namespace="agent-piracy")),
    path("api/agent/", include("apps.diplomacy.api_urls", namespace="agent-diplomacy")),
    path("api/agent/", include("apps.espionage.api_urls", namespace="agent-espionage")),
    path("api/agent/", include("apps.combat.api_urls", namespace="agent-combat")),
]
