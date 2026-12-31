"""The marks an agent keeps on the steps of a construction plan (done, without a slot, paused) go by step number.

A plan changed while its job runs gets new numbers, but the agent, at the end of the cycle, still answers with the old
ones. Those answers used to be stored as they came, on top of other steps (N-444: a fortress the user had put first took
the "no free slot" mark of a temple and was never built)."""

from __future__ import annotations

from .plan_edit import _si

RENUMBERED = "_plan_renumbered"          # {old number: new number} while the running agent still knows the old ones
PLAN_KEYS = ("construction_plan_json", "construction_plan_steps", "construction_summary")


def remap_step_marks(inputs: dict, old_to_new: dict) -> None:
    """N-185: the numbers the agent keeps (skipped, blocked, paused steps) follow their steps to the new numbering."""
    for key in ("skipped_step_indices", "blocked_step_indices"):
        old = inputs.get(key)
        if not isinstance(old, list):
            continue
        inputs[key] = sorted({old_to_new[_si(i)] for i in old if _si(i) in old_to_new})
    paused = inputs.get("unconfirmed_steps")
    if isinstance(paused, dict):
        moved = {}
        for mark, value in paused.items():
            city_id, _, index = str(mark).rpartition(":")
            if _si(index) in old_to_new:
                moved[f"{city_id}:{old_to_new[_si(index)]}"] = value
        inputs["unconfirmed_steps"] = moved


def renumber_steps(inputs: dict, old_to_new: dict, *, running: bool) -> None:
    """The plan got new numbers: the stored marks follow now, and the ones a running agent will send follow later."""
    remap_step_marks(inputs, old_to_new)
    inputs.pop("window_steps", None)             # N-446: told again at the end of the next cycle
    pending = inputs.get("__pending_patch")
    if isinstance(pending, dict):                # an edit made earlier in this cycle holds the plan as it was then
        for key in PLAN_KEYS:
            pending.pop(key, None)
    if not running:
        inputs.pop(RENUMBERED, None)
        return
    before = inputs.get(RENUMBERED)
    if isinstance(before, dict) and before:      # changed twice in the same cycle: the agent knows the first numbers
        old_to_new = {_si(old): old_to_new[_si(mid)] for old, mid in before.items() if _si(mid) in old_to_new}
    inputs[RENUMBERED] = {str(old): new for old, new in old_to_new.items()}


def agent_patch(existing: dict, patch: dict | None) -> dict | None:
    """What the agent sent at the end of its cycle, in the plan's current numbers. Takes the note out of `existing`."""
    renumbered = existing.pop(RENUMBERED, None)
    if not isinstance(renumbered, dict) or not renumbered or not patch:
        return patch
    patch = {key: value for key, value in patch.items() if key not in PLAN_KEYS and key not in (RENUMBERED, "window_steps")}
    remap_step_marks(patch, {_si(old): _si(new) for old, new in renumbered.items()})
    return patch


def lock_plan_job(job):
    """The plan's live job, locked: its cycle may have ended (and the next job taken over) since `job` was read."""
    from ..models import Job

    locked = Job.objects.select_for_update().filter(pk=job.pk).first() or job
    if locked.status in ("queued", "running", "scheduled"):
        return locked
    return (Job.objects.select_for_update()
            .filter(game_account_id=job.game_account_id, action_code=job.action_code,
                    status__in=("queued", "running", "scheduled")).order_by("-created_at").first() or locked)
