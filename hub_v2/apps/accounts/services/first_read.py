"""N-425: a world that starts to be played is read once by itself (Verificar Status), so its panel is never empty."""
from __future__ import annotations

import random
from datetime import timedelta

from django.utils import timezone

CHECK_STATUS = 100
SPACING_SECONDS = (20, 60)          # one login after another, as "Atualizar todas" does


def ask(game_accounts) -> int:
    """Ask for the first reading of the active worlds never read and never asked before. Returns how many."""
    from apps.game.models import AccountSnapshot
    from apps.jobs.models import Job
    from apps.jobs.services.workflows import create_job_with_workflow

    worlds = [ga for ga in game_accounts if ga.active and not ga.blocked and not ga.in_use_elsewhere
              and ga.account.active and ga.account.node_id and ga.account.node.active]
    ids = [ga.pk for ga in worlds]
    known = set(AccountSnapshot._base_manager.filter(game_account__in=ids).values_list("game_account_id", flat=True))
    known |= set(Job._base_manager.filter(game_account__in=ids, action_code=CHECK_STATUS).values_list("game_account_id", flat=True))
    asked, wait = 0, 0
    for ga in worlds:
        if ga.pk in known:
            continue
        when = timezone.now() + timedelta(seconds=wait) if wait else None
        create_job_with_workflow(account=ga.account, game_account=ga, node=ga.account.node, action_code=CHECK_STATUS, inputs={},
                                 status="scheduled" if when else "queued", scheduled_for=when)
        wait += random.randint(*SPACING_SECONDS)
        asked += 1
    return asked


def after_discovery(job) -> int:
    """The worlds this discovery brought (not the ones that were already here)."""
    from apps.accounts.models import GameAccount

    return ask(GameAccount._base_manager.filter(account_id=job.account_id, created_at__gte=job.created_at)
               .select_related("account__node").order_by("server_number", "pk"))
