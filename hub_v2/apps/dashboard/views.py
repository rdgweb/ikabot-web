"""
Dashboard: the first page of the hub (N-64 / N-102).

What needs attention, the empire in numbers, what is happening and what comes next,
the health of the automation, one line per account and a compact system footer.
The data comes from apps.dashboard.services.overview; the page refreshes itself every minute.
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.generic import TemplateView, View

from .services.overview import build_dashboard, dashboard_data


class DashboardView(LoginRequiredMixin, TemplateView):
    template_name = "dashboard/index.html"

    def handle_no_permission(self):
        # N-119: someone not logged in at the address itself sees the public site
        if self.request.path == "/" and not self.request.user.is_authenticated:
            from apps.website.views import home_for

            return home_for(self.request)
        return super().handle_no_permission()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from .services.start import next_step

        ctx["start"] = next_step(getattr(self.request, "organization", None), self.request.user)
        ctx["dash"] = build_dashboard() if ctx["start"] else dashboard_data()       # nothing old while things are arriving
        return ctx


class DashboardLiveView(DashboardView):
    """GET /dashboard/live/ - only the blocks, for the refresh of the open page."""

    template_name = "dashboard/partials/live.html"

    def handle_no_permission(self):
        # the session ended with the page open: send the browser to the login, not the login into a block
        return HttpResponse(status=204, headers={"HX-Redirect": reverse("login")})


class AgentReleaseNoticeView(LoginRequiredMixin, View):
    def get(self, request):
        from apps.access_control.policy import allowed
        from apps.accounts.models import Node
        from apps.accounts.services.agent_versions import classify_agent_version
        from apps.notes.services import get_registry_release
        from apps.orgs.services import DEFAULT_SLUG

        org = getattr(request, "organization", None)
        if not org or org.slug == DEFAULT_SLUG or not allowed(request.user, "organization.nodes.manage", org):
            return HttpResponse(status=204)
        own = list(Node.objects.filter(organization=org, active=True, platform_managed=False)
                   .exclude(agent_version="").values_list("name", "agent_version"))
        if not own:
            return HttpResponse(status=204)
        release = get_registry_release("agent")
        outdated = [(name, version) for name, version in own
                    if classify_agent_version(version, release.version).code == "outdated"]
        if release.error or not outdated:
            return HttpResponse(status=204)
        return render(request, "dashboard/partials/agent_release_notice.html", {
            "outdated": outdated, "version": release.version,
            "notice_key": f"agent-release:{request.user.pk}:{org.pk}:{release.version}",
        })
