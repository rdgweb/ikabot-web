"""N-235: the bell, the notices page and where each kind of notice reaches the person."""
from __future__ import annotations

from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from . import catalog, services
from .models import Notification, NotificationPreference

BELL_LIMIT = 15


def _org(request):
    return getattr(request, "organization", None)


def _can_open(request, target: str) -> bool:
    """N-364: a notice never leads to a page the person is not allowed to see (platform pages are not for members)."""
    from urllib.parse import urlsplit

    from apps.access_control.catalog import required_permission
    from apps.access_control.policy import allowed

    if request.user.is_superuser:
        return True
    permission = required_permission(urlsplit(target).path)
    return permission is None or allowed(request.user, permission, _org(request))


def _decorate(rows):
    today = timezone.localdate()
    out = []
    for row in rows:
        kind = catalog.spec(row.kind)
        category = catalog.CATEGORIES.get(row.category) or catalog.CATEGORIES["jogo"]
        day = timezone.localtime(row.created_at).date()
        out.append({
            "n": row, "icon": kind.get("icon", category["icon"]), "color": category["color"], "soft": category["soft"],
            "category_label": category["label"],
            "day": "Hoje" if day == today else ("Ontem" if day == today - timedelta(days=1) else "Antes"),
        })
    return out


class BellCountView(LoginRequiredMixin, View):
    """The number on the bell (polled every minute)."""

    def get(self, request):
        try:
            services.sync(request.user, _org(request))
            new = services.unread_count(request.user, _org(request))
        except Exception:  # noqa: BLE001 -- the bell never breaks a page
            new = 0
        return render(request, "notifications/partials/bell_count.html", {"new": new})


class BellListView(LoginRequiredMixin, View):
    """Opening the bell: the latest notices; nothing becomes read until it is opened or marked."""

    def get(self, request):
        services.sync(request.user, _org(request))
        tab = "all" if request.GET.get("tab") == "all" else "unread"
        qs = services.visible(request.user, _org(request)).filter(archived_at__isnull=True)
        unread = qs.filter(read_at__isnull=True).count()
        if tab == "unread":
            qs = qs.filter(read_at__isnull=True)
        return render(request, "notifications/partials/bell_list.html", {
            "rows": _decorate(qs[:BELL_LIMIT]), "tab": tab, "unread": unread})


class OpenView(LoginRequiredMixin, View):
    """A notice clicked: it is read, and the person goes to what it is about."""

    def get(self, request, pk):
        notice = get_object_or_404(Notification, pk=pk, user=request.user)
        if notice.read_at is None:
            notice.read_at = timezone.now()
            notice.save(update_fields=["read_at"])
        # N-364: the thing it is about, else the page of its kind, else the notice itself in full -- never a dead end
        address = services.current_address(notice)
        gone = not address and bool(notice.url)              # N-447: what it was about was cleaned up; its text still tells it
        for target in (address, *(() if gone else catalog.destinations(notice.kind))):
            if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()},
                                                          require_https=request.is_secure()) and _can_open(request, target):
                return redirect(target)
        return redirect("notifications:detail", pk=notice.pk)


class NoticeDetailView(LoginRequiredMixin, View):
    """N-364: a notice that has nowhere else to go, shown whole."""

    def get(self, request, pk):
        notice = get_object_or_404(Notification, pk=pk, user=request.user)
        if notice.read_at is None:
            notice.read_at = timezone.now()
            notice.save(update_fields=["read_at"])
        return render(request, "notifications/detail.html", {"row": _decorate([notice])[0]})


def _filtered(request):
    qs = services.visible(request.user, _org(request))
    state = request.GET.get("state") or request.POST.get("state") or "unread"
    category = request.GET.get("cat") or request.POST.get("cat") or ""
    query = (request.GET.get("q") or "").strip()
    if state == "archived":
        qs = qs.filter(archived_at__isnull=False)
    else:
        qs = qs.filter(archived_at__isnull=True)
        if state == "unread":
            qs = qs.filter(read_at__isnull=True)
    if category in catalog.CATEGORIES:
        qs = qs.filter(category=category)
    if query:
        qs = qs.filter(Q(title__icontains=query) | Q(body__icontains=query))
    return qs, state, category, query


class MarkReadView(LoginRequiredMixin, View):
    """Mark as read: one notice, or everything in the current filter."""

    def post(self, request, pk=None):
        now = timezone.now()
        if pk is not None:
            Notification.objects.filter(pk=pk, user=request.user, read_at__isnull=True).update(read_at=now)
        else:
            qs, *_ = _filtered(request)
            qs.filter(read_at__isnull=True).update(read_at=now)
        if request.POST.get("from") == "bell":
            return BellListView().get(request)
        return _back(request)


class ArchiveView(LoginRequiredMixin, View):
    def post(self, request, pk):
        notice = get_object_or_404(Notification, pk=pk, user=request.user)
        if notice.archived_at is None:
            notice.archived_at = timezone.now()
            notice.read_at = notice.read_at or notice.archived_at
        else:
            notice.archived_at = None                   # back from the archive
        notice.save(update_fields=["archived_at", "read_at"])
        return _back(request)


def _back(request):
    back = request.POST.get("next") or "/avisos/"
    if not url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        back = "/avisos/"
    return redirect(back)


class CenterView(LoginRequiredMixin, View):
    template_name = "notifications/center.html"

    def get(self, request):
        services.sync(request.user, _org(request))
        qs, state, category, query = _filtered(request)
        page = Paginator(qs, 15).get_page(request.GET.get("page"))
        base = services.visible(request.user, _org(request)).filter(archived_at__isnull=True, read_at__isnull=True)
        counts = dict(base.values_list("category").annotate(n=Count("pk")))
        categories = [{"key": key, **meta, "unread": counts.get(key, 0)} for key, meta in catalog.categories(request.user).items()]
        return render(request, self.template_name, {
            "rows": _decorate(page.object_list), "page": page, "state": state, "category": category, "query": query,
            "categories": categories, "unread_total": sum(counts.values()),
        })


class PreferencesView(LoginRequiredMixin, View):
    template_name = "notifications/preferences.html"

    def get(self, request):
        pref = NotificationPreference.objects.filter(user=request.user).first()
        data = pref.data if pref else {}
        telegram = _telegram_config(_org(request))
        groups = []
        for key, meta in catalog.categories(request.user).items():
            rows = []
            for kind, item in catalog.KINDS.items():
                if item["category"] != key or item.get("hidden"):
                    continue
                field = item.get("telegram") or ""
                rows.append({
                    "kind": kind, "label": item["label"], "locked": bool(item.get("locked")),
                    "bell": catalog.wants(data, kind, "bell"), "email": catalog.wants(data, kind, "email"),
                    "telegram": (bool(getattr(telegram, field, False)) if telegram is not None and field else None),
                })
            groups.append({"key": key, **meta, "rows": rows})
        from django.conf import settings

        return render(request, self.template_name, {"groups": groups, "email": request.user.email,
                                                    "email_ready": getattr(settings, "EMAIL_READY", False)})

    def post(self, request):
        data = {}
        for kind, item in catalog.KINDS.items():
            if item.get("locked") or item.get("hidden") or item["category"] not in catalog.categories(request.user):
                continue
            data[kind] = {"bell": request.POST.get(f"{kind}:bell") == "on", "email": request.POST.get(f"{kind}:email") == "on"}
        NotificationPreference.objects.update_or_create(user=request.user, defaults={"data": data})
        messages.success(request, "Preferências de avisos salvas.")
        return redirect("notifications:preferences")


def _telegram_config(organization):
    if organization is None:
        return None
    from apps.telegram.models import TelegramBotConfig

    return TelegramBotConfig._base_manager.filter(organization=organization).order_by("pk").first()


class ReleaseNotesView(LoginRequiredMixin, View):
    """N-366: what each new version brought, as written for the people who use the system."""

    def get(self, request):
        from apps.notes.models import ChangeLogEntry

        rows = list(ChangeLogEntry.objects.filter(visibility="published").order_by("-created_at")[:80])
        # one step of the timeline per deploy: what went out within half an hour, the system on the left, the agent on the right
        steps = []
        for entry in rows:
            side = "agent" if entry.component == "agent" else "hub"
            if not steps or (steps[-1]["when"] - entry.created_at).total_seconds() > 1800:
                steps.append({"when": entry.created_at, "hub": [], "agent": []})
            steps[-1][side].append(entry)
        current = {side: next((e.published_version for e in rows if (e.component == "agent") == (side == "agent")), "")
                   for side in ("hub", "agent")}
        mine = _my_agents([e for e in rows if e.component == "agent"], current["agent"])
        return render(request, "notifications/releases.html", {"steps": steps, "current": current, "mine": mine})


def _version(value) -> tuple:
    try:
        return tuple(int(part) for part in str(value or "").strip().lstrip("v").split("."))
    except ValueError:
        return ()


def _my_agents(agent_entries, latest) -> list:
    """Where the user's accounts are: each agent (node) with its version and accounts; the agent card of that
    version (or the last one before it) is marked "Suas contas estão aqui"."""
    from apps.accounts.models import GameAccount
    from apps.jobs.services.eligibility import enabled_game_accounts

    by_node = {}
    for ga in GameAccount.objects.filter(enabled_game_accounts()).select_related("account__node").order_by("name"):
        node = ga.account.node if ga.account_id else None
        if node is None:
            continue
        item = by_node.setdefault(node.pk, {"node": node.name, "version": node.agent_version or "", "accounts": []})
        item["accounts"].append(ga.name)
    mine = sorted(by_node.values(), key=lambda i: (_version(i["version"]), i["node"]), reverse=True)
    versioned = sorted((e for e in agent_entries if _version(e.published_version)), key=lambda e: _version(e.published_version), reverse=True)
    for item in mine:
        item["behind"] = bool(latest and _version(item["version"]) and _version(item["version"]) < _version(latest))
        card = next((e for e in versioned if _version(e.published_version) <= _version(item["version"])), None)
        if card is not None:
            here = getattr(card, "here", None) or []
            here.append(item)
            card.here = here
    return mine
