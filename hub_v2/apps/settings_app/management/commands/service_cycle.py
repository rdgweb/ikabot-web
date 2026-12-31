"""Run once for an external scheduler, or continuously alongside the Hub."""
import logging
import time
from datetime import timedelta

from django.core.cache import cache
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from apps.billing.service_mail import deliver, trial_notices
from apps.piracy import prize
from apps.settings_app import maintenance, operations
from apps.users.models import AccountProtection
from apps.users.privacy import erase_due

logger = logging.getLogger(__name__)


def cleanup():
    ids = AccountProtection.objects.filter(erase_after__lte=timezone.now()).order_by("erase_after")
    for user_id in ids.values_list("user_id", flat=True)[:50]:
        try:
            erase_due(user_id)
        except Exception:
            logger.exception("Could not process account closure for user %s", user_id)
    cleanup_invites()


def cleanup_invites():
    """What the privacy policy promises: requests for an invitation are not kept beyond 12 months."""
    from apps.website.models import InviteRequest

    InviteRequest.objects.filter(created_at__lt=timezone.now() - timedelta(days=365)).delete()


def cycle():
    if not cache.add("service:cycle", 1, 55):
        return
    cache.set("service:worker", True, 300)
    tasks = [maintenance.tick, operations.check_monitors, cleanup, prize.tick]
    if cache.add("service:trial", 1, 900):
        tasks.append(trial_notices)
    tasks.append(deliver)
    for task in tasks:
        try:
            task()
        except Exception:
            logger.exception("Service task failed: %s", task.__name__)


class Command(BaseCommand):
    help = "Manutenção, monitoramento, exclusões e e-mails do serviço."

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")

    def handle(self, *args, **options):
        while True:
            try:
                close_old_connections()
                cycle()
            except Exception:
                if not options["loop"]:
                    raise
                logger.exception("Service cycle failed")
            finally:
                close_old_connections()
            if not options["loop"]:
                return
            time.sleep(60)

