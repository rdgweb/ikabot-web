"""
Service: sync game accounts from discover_characters results.

Called when a Job with action_code=101 (discover_characters) finishes
successfully. Creates or updates GameAccount records under the parent
Account.
"""

import logging
from typing import Any

from django.db import transaction

from apps.accounts.models import Account, GameAccount

logger = logging.getLogger(__name__)


HELD_TEXT = "Esta conta já está em uso em outro cadastro."


def held_by(account):
    """N-407: the other active account that already plays this lobby (any organization). A character never leaves its
    lobby, so one active character in common means the whole lobby is the same."""
    mine = set(GameAccount._base_manager.filter(account_id=account.pk).values_list("lobby_account_id", "server_id"))
    if not mine:
        return None
    others = (GameAccount._base_manager
              .filter(lobby_account_id__in={lobby for lobby, _ in mine}, active=True, account__active=True)
              .exclude(account_id=account.pk).select_related("account__organization").order_by("created_at"))
    return next((ga.account for ga in others if (ga.lobby_account_id, ga.server_id) in mine), None)


def hold(account, other) -> None:
    """The lobby stays with who has it: here every character is kept paused, and the platform's administrators are
    told once. Nothing shown to this organization says who the other one is."""
    from apps.jobs.models import Job, JobLog
    from apps.notifications.services import deliver, members

    GameAccount._base_manager.filter(account_id=account.pk).update(active=False, in_use_elsewhere=True)
    mine, theirs = account.organization, other.organization
    deliver(members(None), kind="duplicate_account", title=f"Conta em dois cadastros: {account.label}",
            body=f"Já ativa em {theirs or 'sem organização'}, pausada em {mine or 'sem organização'}",
            url=f"/sistema/organizacoes/{mine.pk}/" if mine else "", source_key=f"dup_account:{account.pk}:{other.pk}")
    job = Job._base_manager.filter(account_id=account.pk, action_code=101).order_by("-created_at").first()
    if job is not None:
        JobLog._base_manager.create(job=job, level="warn", message=HELD_TEXT)


def may_turn_on(account) -> bool:
    """Turning one of its characters on: refused while another active account plays the lobby; free again, the mark goes."""
    if held_by(account) is not None:
        return False
    GameAccount._base_manager.filter(account_id=account.pk, in_use_elsewhere=True).update(in_use_elsewhere=False)
    return True


def sync_game_accounts(account_id: str, characters_data: list[dict[str, Any]]) -> int:
    """
    Create/update GameAccount records from discover_characters output.

    Parameters
    ----------
    account_id : str
        UUID of the parent (lobby) Account.
    characters_data : list[dict]
        List of character dicts as returned by the agent, each containing:
          - lobby_account_id (int)
          - server_id (str, e.g. "s61-br")
          - server_language (str, e.g. "br")
          - server_number (int, e.g. 61)
          - name (str, player name)
          - account_group (str, e.g. "br_61")
          - blocked (bool)

    Returns
    -------
    int
        Number of GameAccount records created or updated.
    """
    try:
        account = Account.objects.get(pk=account_id)
    except Account.DoesNotExist:
        logger.error("sync_game_accounts: Account %s not found", account_id)
        return 0

    from apps.billing.quotas import plan_lock
    from apps.billing.services import room_for

    if not characters_data:
        logger.warning(
            "sync_game_accounts: empty characters_data for account %s",
            account_id,
        )
        return 0

    count = 0
    seen_keys = set()
    # N-407: an account already at work keeps its lobby; any other one checks who has it first
    at_work = GameAccount._base_manager.filter(account_id=account.pk, active=True).exists()

    for char in characters_data:
        lobby_account_id = char.get("lobby_account_id")
        server_id = char.get("server_id", "")

        if not lobby_account_id or not server_id:
            logger.warning(
                "sync_game_accounts: skipping character with missing "
                "lobby_account_id or server_id: %s",
                char,
            )
            continue

        seen_keys.add((lobby_account_id, server_id))

        defaults = {
            "server_language": char.get("server_language", ""),
            "server_number": char.get("server_number", 0),
            "name": char.get("name", ""),
            "account_group": char.get("account_group", ""),
            "blocked": char.get("blocked", False),
        }

        with transaction.atomic():
            organization = account.organization if getattr(account, "organization_id", None) else None
            plan_lock(organization)
            was_blocked = GameAccount._base_manager.filter(
                account=account, lobby_account_id=lobby_account_id, server_id=server_id, blocked=True).exists()
            game_account, created = GameAccount.objects.update_or_create(
                account=account,
                lobby_account_id=lobby_account_id,
                server_id=server_id,
                defaults=defaults,
            )
            # N-124: a new sub-account beyond the plan arrives paused; the customer chooses which ones work.
            # N-301: so does one the game unblocked (blocked ones don't count in the plan)
            if ((created or was_blocked) and organization is not None and game_account.active and not game_account.blocked
                    and not room_for(organization, 0)):
                game_account.active = False
                game_account.save(update_fields=["active", "updated_at"])

        action = "created" if created else "updated"
        logger.info(
            "GameAccount %s: lobby_id=%s server=%s name=%s",
            action, lobby_account_id, server_id, char.get("name", ""),
        )
        count += 1

    # Mark game accounts not in the latest discovery as inactive
    if seen_keys:
        existing = GameAccount.objects.filter(account=account)
        for ga in existing:
            key = (ga.lobby_account_id, ga.server_id)
            if key not in seen_keys:
                ga.active = False
                ga.save(update_fields=["active", "updated_at"])
                logger.info(
                    "GameAccount deactivated (no longer in lobby): "
                    "lobby_id=%s server=%s",
                    ga.lobby_account_id, ga.server_id,
                )

    if not at_work:
        other = held_by(account)
        if other is not None:
            hold(account, other)
        elif GameAccount._base_manager.filter(account_id=account.pk, in_use_elsewhere=True).exists():
            may_turn_on(account)      # free again: the characters stay paused until someone turns them on

    logger.info(
        "sync_game_accounts: processed %d characters for account %s",
        count, account_id,
    )
    return count


def create_discover_job(account: Account) -> "Job | None":
    """
    Create a discover_characters job (action_code=101) for a lobby Account.

    The job will be auto-enqueued by the jobs signal.

    Returns the created Job or None if the account has no node.
    """
    from apps.jobs.services.workflows import create_job_with_workflow

    if not account.node_id:
        logger.warning(
            "create_discover_job: account %s has no node, skipping",
            account.pk,
        )
        return None

    job = create_job_with_workflow(
        account=account,
        node=account.node,
        action_code=101,
        inputs={},
        status="queued",
    )
    logger.info(
        "discover_characters job %s created for account %s",
        job.pk, account.pk,
    )
    return job
