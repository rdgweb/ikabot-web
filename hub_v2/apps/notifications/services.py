"""N-235: who receives a notice, how it is kept and where else it goes.

A notice belongs to one person. Game events, plan changes and security reach the people of the organization the
account belongs to (or the person concerned); incidents, support replies and waiting captchas are picked up when
the bell is looked at (sync). Each person chooses, per kind, the bell and the e-mail (catalog.py); the Telegram
keeps its own switches on the Telegram page.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import catalog

logger = logging.getLogger("notifications")

JOB_PAGE = re.compile(r"/jobs/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/")
GROUP_WINDOW = timedelta(hours=12)       # the same thing again, while unread, adds to the notice instead of a new one


def _preferences(user) -> dict:
    from .models import NotificationPreference

    pref = NotificationPreference.objects.filter(user=user).only("data").first()
    return pref.data if pref else {}


def members(organization):
    """The active people of an organization; for the platform's own events (no organization), its administrators."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    if organization is None:
        return list(User.objects.filter(is_active=True, is_superuser=True))
    return list(User.objects.filter(is_active=True, memberships__organization=organization).distinct())


def deliver(users, *, kind: str, title: str, body: str = "", url: str = "", organization=None,
            source_key: str = "", group_key: str = "", tone: str | None = None, when=None) -> int:
    """Keep the notice for each person who wants it in the bell; e-mail it to who wants it by e-mail."""
    from .models import Notification

    item = catalog.spec(kind)
    made = 0
    now = when or timezone.now()
    for user in users:
        try:
            prefs = _preferences(user)
            notice = None
            if catalog.wants(prefs, kind, "bell"):
                notice, fresh = _keep(Notification, user, kind=kind, category=item["category"], title=title, body=body,
                                      url=url, organization=organization, source_key=source_key, group_key=group_key,
                                      tone=item.get("tone", "") if tone is None else tone, when=now)
                made += 1 if fresh else 0
                if not fresh:
                    continue                 # a repeat (or already known): no second e-mail
            if catalog.wants(prefs, kind, "email") and getattr(user, "email", ""):
                _email_later(user, title, body, url, notice, organization=organization, kind=kind)
        except Exception:  # noqa: BLE001 -- a notice never breaks what caused it
            logger.warning("notice %s for user %s failed", kind, getattr(user, "pk", None), exc_info=True)
    return made


def _keep(Notification, user, *, kind, category, title, body, url, organization, source_key, group_key, tone, when):
    title, body, url = str(title)[:180], str(body or "")[:300], str(url or "")[:300]
    if source_key and Notification.objects.filter(user=user, source_key=source_key).exists():
        return None, False
    if group_key:
        same = (Notification.objects.filter(user=user, group_key=group_key, read_at__isnull=True, archived_at__isnull=True,
                                            created_at__gte=when - GROUP_WINDOW).order_by("-created_at").first())
        if same is not None:
            same.count += 1
            if kind == "island_monitor":
                title, body, url = _join_islands(same, title, body, url)
            same.title, same.body, same.url, same.created_at = title, body, url or same.url, when
            same.save(update_fields=["count", "title", "body", "url", "created_at"])
            return same, False
    try:
        with transaction.atomic():
            return Notification.objects.create(
                user=user, organization=organization, category=category, kind=kind, title=title, body=body, url=url,
                tone=tone, source_key=source_key, group_key=group_key, created_at=when), True
    except IntegrityError:
        return None, False


def _join_islands(same, title, body, url) -> tuple[str, str, str]:
    """N-440: changes on several islands in one notice name all of them, and the map opens since the first."""
    islands = list(dict.fromkeys(re.findall(r"\[\d{1,3}:\d{1,3}\]", f"{title} {same.title} {same.body}")))
    since = re.search(r"&since=\d+", same.url or "")
    if since and "&since=" in url:
        url = re.sub(r"&since=\d+", since[0], url)
    if len(islands) > 1:
        title, body = f"Mudança em {len(islands)} ilhas", " · ".join(islands)[:300]
    return title, body, url


def _email_later(user, title, body, url, notice, *, organization=None, kind="") -> None:
    if not getattr(settings, "EMAIL_READY", False):
        return
    link = f"{settings.SITE_URL}{url}" if url and getattr(settings, "SITE_URL", "") and url.startswith("/") else ""
    item = catalog.spec(kind)
    when = f"• Quando: {timezone.localtime():%d/%m/%Y às %H:%M}"
    text = "\n\n".join(part for part in (body, when, f"Ver no IkaHub:\n{link}" if link else "") if part)
    tone = {"good": "win", "bad": "alert", "warn": "plan"}.get(item.get("tone"), "info")

    def send():
        from .mail import send_mail

        try:
            send_mail(f"IkaHub: {title}"[:120], text, None, [user.email], user=user, organization=organization, title=title,
                      label=item["label"], tone=tone, links=(("Escolher quais avisos recebo", "/avisos/preferencias/"),))
            if notice is not None:
                type(notice).objects.filter(pk=notice.pk).update(emailed_at=timezone.now())
        except Exception:  # noqa: BLE001
            logger.warning("notice e-mail to user %s failed", user.pk, exc_info=True)

    threading.Thread(target=send, daemon=True).start()


# ── from the events the hub already has ──────────────────────────────────────────────────────────────────────

def from_game_event(event_key: str, *, game_account=None, account=None, title: str = "", body: str = "", job=None,
                    **extra) -> int:
    """Everything the Telegram dispatcher is told about (attacks, failed jobs, messages...) also reaches the bell."""
    from core.templatetags.hub_tags import action_name

    kind = catalog.kind_of_event(event_key)
    account = account or getattr(game_account, "account", None) or getattr(job, "account", None)
    organization = getattr(account, "organization", None)
    who = getattr(game_account, "name", "") or getattr(game_account, "server_id", "")
    if job is not None and kind == "job_failed" and not title:
        title = f"Falhou: {action_name(job.action_code)}"
    title = (title or extra.get("subject") or catalog.spec(kind)["label"]).strip().splitlines()[0]
    lines = [line.strip() for line in str(body or "").splitlines() if line.strip()]
    if kind == "island_monitor":           # N-440: what changed; the island is already in the title
        lines = [" · ".join(str(extra.get("changes") or "").splitlines() or lines[1:] or lines)]
    first = lines[0] if lines else ""
    city = str(extra.get("city_name") or "")
    detail = " · ".join(part for part in (who, city, first) if part)
    url = _address(kind, job=job, title=title, extra=extra, game_account=game_account)
    target = getattr(game_account, "pk", None) or getattr(account, "pk", None) or "-"
    group = "" if kind == "diplomacy_message" else f"{kind}:{target}:{getattr(job, 'action_code', '')}"
    return deliver(members(organization), kind=kind, title=title, body=detail, url=url, organization=organization,
                   group_key=group)


def _address(kind: str, *, job=None, title: str = "", extra: dict | None = None, game_account=None) -> str:
    """N-364: what a game notice opens -- the thing itself when it is known, else the page of its kind."""
    extra = extra or {}
    if kind == "island_monitor" and game_account is not None:
        from apps.worldintel.services.changes import map_url

        found = map_url(extra.get("coords") or title, game_account.server_id, since=timezone.now())
        if found:
            return found
    if kind == "combat_report" and extra.get("report_id"):
        return f"/combat/{extra['report_id']}/"
    if job is None and kind == "piracy_cycle" and game_account is not None:
        job = _piracy_job(game_account_id=game_account.pk)
    if job is not None:
        return f"/jobs/{job.pk}/"
    return catalog.destination(kind)     # checked again when opened: a page the person cannot see is skipped


def _piracy_job(**whose):
    """N-447: the piracy job that runs or will run, where the card of the special cycle is."""
    from apps.jobs.models import Job

    return (Job.objects.filter(action_code=17, status__in=("queued", "running", "scheduled"), **whose)
            .order_by("-created_at").first())


def _job_address(notice) -> str:
    """N-447: a job the clean-up already took has no page: "" (the notice itself is shown). The piracy cycle opens the
    job of today, not the one of the day of the notice; the ones kept before this only have the account's name."""
    from apps.jobs.models import Job

    found = JOB_PAGE.match(notice.url)
    job = Job.objects.filter(pk=found[1]).first() if found else None
    if notice.kind == "piracy_cycle":
        name = notice.body.split(" · ")[0].strip()
        whose = ({"game_account_id": job.game_account_id} if job else
                 {"game_account__name": name, "game_account__account__organization_id": notice.organization_id})
        job = _piracy_job(**whose) or job
    return f"/jobs/{job.pk}/" if job else ""


def current_address(notice) -> str:
    """N-440: an island notice from before the map listed the changes opens it as the new ones do."""
    if notice.kind == "piracy_cycle" or JOB_PAGE.match(notice.url):
        return _job_address(notice)
    if notice.kind != "island_monitor" or not notice.url.startswith("/intel/islands/?q="):
        return notice.url
    from apps.worldintel.models import IslandChange
    from apps.worldintel.services.changes import coordinates, map_url

    spot = coordinates(notice.url)
    row = spot and IslandChange._base_manager.filter(game_account__account__organization_id=notice.organization_id,
                                                     x=spot[0], y=spot[1]).order_by("-seen_at").first()
    return map_url(notice.url, row.server_id, since=notice.created_at - GROUP_WINDOW) if row else notice.url


def for_organization(organization, kind: str, title: str, body: str = "", url: str = "", source_key: str = "") -> int:
    return deliver(members(organization), kind=kind, title=title, body=body, url=url, organization=organization,
                   source_key=source_key)


# ── picked up when the bell is looked at ─────────────────────────────────────────────────────────────────────

def sync(user, organization) -> None:
    """Incidents, support replies and waiting captchas become notices (once each), at most once a minute."""
    from django.core.cache import cache

    key = f"notices_sync:{user.pk}:{getattr(organization, 'pk', '-')}"
    if not cache.add(key, 1, 60):
        return
    for step in (_sync_incidents, _sync_tickets, _sync_captchas):
        try:
            step(user, organization)
        except Exception:  # noqa: BLE001
            logger.warning("notice sync %s failed for user %s", step.__name__, user.pk, exc_info=True)


def _sync_incidents(user, organization):
    from apps.service_status.services import published

    for incident in published().filter(last_public_at__gte=timezone.now() - timedelta(days=3))[:5]:
        deliver([user], kind="incident", title=incident.title, body=incident.get_status_display(),
                url=f"/situacao/{incident.pk}/", organization=None, tone="" if incident.closed else "warn",
                source_key=f"incident:{incident.pk}:{incident.last_public_at:%Y%m%d%H%M%S%f}", when=incident.last_public_at)


def _sync_tickets(user, organization):
    from apps.access_control.policy import allowed
    from apps.support.services import unread_for

    platform = allowed(user, "platform.support.view")
    unread = list(unread_for(user, organization, platform)[:20])
    _read_what_was_seen(user, "ticket:", {f"ticket:{t.pk}:" for t in unread})
    for ticket in unread[:5]:
        stamp = ticket.last_customer_at if platform else ticket.last_staff_at
        if stamp is None:
            continue
        deliver([user], kind="ticket", title=f"{ticket.code}: {ticket.subject}",
                body="Nova mensagem do cliente" if platform else "Resposta no seu chamado",
                url=f"/suporte/{'atendimento/' if platform else ''}{ticket.pk}/", organization=organization,
                source_key=f"ticket:{ticket.pk}:{stamp:%Y%m%d%H%M%S%f}", when=stamp)


def _sync_captchas(user, organization):
    from apps.captcha.models import CaptchaChallenge

    if organization is None:
        return
    pending = CaptchaChallenge.objects.filter(status__in=("pending", "solving"),
                                              created_at__gte=timezone.now() - timedelta(hours=6))
    pending = list(pending.order_by("-created_at")[:20])
    _read_what_was_seen(user, "captcha:", {f"captcha:{c.pk}:" for c in pending})
    for challenge in pending[:5]:
        deliver([user], kind="captcha", title="Captcha esperando", body=challenge.get_captcha_type_display(),
                url="/captcha/pending/", organization=organization, source_key=f"captcha:{challenge.pk}:",
                when=challenge.created_at)


def _read_what_was_seen(user, prefix, still_open):
    """A ticket already read on its page, a captcha already solved: its notice is read too."""
    from .models import Notification

    done = [n.pk for n in Notification.objects.filter(user=user, read_at__isnull=True, source_key__startswith=prefix)
            .only("pk", "source_key") if not any(n.source_key.startswith(key) for key in still_open)]
    if done:
        Notification.objects.filter(pk__in=done).update(read_at=timezone.now())


# ── reading ──────────────────────────────────────────────────────────────────────────────────────────────────

def visible(user, organization):
    """A person's notices in the organization they are looking at (and the platform-wide ones)."""
    from django.db.models import Q

    from .models import Notification

    scope = Q(organization__isnull=True)
    if organization is not None:
        scope |= Q(organization=organization)
    return Notification.objects.filter(user=user).filter(scope)


def unread_count(user, organization) -> int:
    return visible(user, organization).filter(read_at__isnull=True, archived_at__isnull=True).count()


# ── new versions ─────────────────────────────────────────────────────────────────────────────────────────────

def announce_release(*, title: str, body: str, version: str, component: str = "hub", note=None):
    """N-366: a new version, told to everybody: the published entry on the Novidades page and the "Novas versões"
    notice (each person's preference decides the bell and the e-mail). Written for the people who use the system:
    nothing internal (addresses, accounts, machines)."""
    from django.contrib.auth import get_user_model

    from apps.notes.services import record_change
    from core.templatetags.hub_tags import no_marks

    entry = record_change(title=title, body=body, component=component, version=version, visibility="published",
                          published_version=version, note=note)
    first = no_marks(next((line.strip() for line in body.splitlines() if line.strip()), ""))
    users = list(get_user_model().objects.filter(is_active=True))
    sent = deliver(users, kind="update", title=f"Nova versão {version}: {title}", body=first,
                   url=f"/avisos/novidades/#r{entry.pk}", organization=None, source_key=f"release:{entry.pk}")
    return entry, sent
