"""
Espionagem views — lista de relatórios de espionagem.
"""

from __future__ import annotations

from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import redirect
from django.db.models import Q
from django.urls import reverse
from django.views import View

from core.mixins.views import FilterSortListView

from .filters import SpyReportFilter
from .models import SpyReport
from apps.jobs.services.eligibility import enabled_game_accounts, shown_records


class SpyReportListView(FilterSortListView):
    """Lista de relatórios de espionagem com filtros."""

    model = SpyReport
    filterset_class = SpyReportFilter
    template_name = "espionage/list.html"
    partial_template_name = "espionage/partials/table.html"
    paginate_by = 25
    ordering_fields = [
        "target_owner", "target_city_name", "subject",
        "result_status", "agents_sent", "agents_lost", "date_str", "created_at",
    ]
    default_ordering = "-created_at"
    queryset = SpyReport.objects.select_related(
        "game_account", "game_account__account"
    )

    def get_queryset(self):
        reports = super().get_queryset().filter(shown_records())
        if self.request.GET.get("report"):
            from uuid import UUID
            try:
                return reports.filter(pk=UUID(self.request.GET["report"]))
            except ValueError:
                return reports.none()
        return reports

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        attach_target_players(ctx.get("object_list") or [])
        return ctx


def attach_target_players(reports) -> None:
    """The target player's alliance and total score from the latest world dump (by id, or by name when the report
    has no id), and that dump for the links to Inteligência."""
    from apps.worldintel.models import WorldDump, WorldDumpCity, WorldDumpPlayer

    reports = list(reports)
    dump = WorldDump.objects.order_by("-captured_at").first()
    by_id: dict[str, WorldDumpPlayer] = {}
    by_name: dict[str, WorldDumpPlayer] = {}
    if dump is not None:
        ids = {r.target_owner_id for r in reports if r.target_owner_id}
        names = {r.target_owner for r in reports if r.target_owner and not r.target_owner_id}
        rows = WorldDumpPlayer.objects.filter(dump=dump).filter(Q(owner_id__in=ids) | Q(owner_name__in=names))
        for row in rows:
            by_id[row.owner_id] = row
            by_name[row.owner_name.lower()] = row
        city_ids = {r.target_city_id for r in reports if r.target_city_id}
        cities_in_dump = set(WorldDumpCity.objects.filter(dump=dump, game_city_id__in=city_ids).values_list("game_city_id", flat=True))
    else:
        cities_in_dump = set()
    for report in reports:
        player = by_id.get(report.target_owner_id or "") or by_name.get((report.target_owner or "").lower())
        report.target_ally_tag = player.ally_tag if player else ""
        report.target_score = player.total_score if player else None
        report.target_owner_key = player.owner_id if player else (report.target_owner_id or "")
        report.intel_dump = str(dump.pk) if dump is not None else ""
        report.target_in_dump = player is not None
        report.city_in_dump = (report.target_city_id or "") in cities_in_dump      # a city founded after the dump is not there


class SpyReportDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        SpyReport.objects.filter(pk=pk).delete()
        response = HttpResponse(status=204)
        response["HX-Redirect"] = (
            request.META.get("HTTP_REFERER") or reverse("espionage:list")
        )
        return response


class SpyReportBulkDeleteView(LoginRequiredMixin, View):
    def post(self, request):
        ids = request.POST.getlist("ids")
        if ids:
            SpyReport.objects.filter(pk__in=ids).delete()
        return redirect("espionage:list")


class SharingView(LoginRequiredMixin, View):
    """N-423: take part in the shared readings, or stop. The owner of the organization decides."""

    def _panel(self, request):
        from django.shortcuts import render
        from apps.accounts.models import GameAccount
        from .services.sharing import summary

        servers = set(GameAccount.objects.filter(enabled_game_accounts()).values_list("server_id", flat=True))
        return render(request, "espionage/partials/sharing.html", {
            **summary(request.organization, servers), "may_change": self._may_change(request)})

    @staticmethod
    def _may_change(request) -> bool:
        from apps.orgs.models import Membership
        from apps.orgs.views import membership_of

        return request.organization is not None and (
            request.user.is_superuser or getattr(membership_of(request), "role", "") == Membership.OWNER)

    def get(self, request):
        return self._panel(request)

    def post(self, request):
        from apps.audit.services import record
        from apps.orgs.services import preferences_of
        from apps.worldintel.views import targets_changed
        from .services.sharing import is_blocked, news

        if not self._may_change(request) or is_blocked(request.organization):
            return HttpResponse(status=403)
        choice = preferences_of(request.organization)
        news(request.organization)                       # whoever received from this one works the page out again
        choice.share_readings = request.POST.get("on") == "1"
        choice.save(update_fields=["share_readings", "updated_at"])
        news(request.organization)
        targets_changed(request.organization)
        record("espionage.sharing", target=request.organization,
               target_label=f"{request.organization.name} · {'ligado' if choice.share_readings else 'desligado'}")
        return self._panel(request)


class SpyPresenceView(LoginRequiredMixin, View):
    """N-377: who is spying whom right now (panel on top of the espionage page)."""

    def get(self, request):
        from django.shortcuts import render
        from apps.accounts.models import GameAccount
        from .services.presence import board

        accounts = GameAccount.objects.filter(enabled_game_accounts())
        return render(request, "espionage/partials/presence.html", board(accounts))
