"""Execute a single job payload using the existing runner stack."""

from __future__ import annotations

import logging
import random
import threading
import time

import requests

from core.config import settings
from core.hub_client import HubClient
from core.runner_registry import get_runner
from sessions import SessionManager
from sessions.game_session_service import LoginCooldownActive

logger = logging.getLogger(__name__)


# A random extra on the rescheduling of recurring actions with a fixed interval.
# Only later (never earlier): 0 to 10% of the interval, at most 15 min. Intervals under
# 2 min stay as they are. Not listed: actions with an exact time (alerts, combat,
# movements) and those that already draw their own time (6, 17, 19, 37, 702, 902, 1006).
RESCHEDULE_JITTER_ACTIONS = {3, 16, 18, 22, 30, 601, 1002, 1003, 1005, 1007, 1203}
RESCHEDULE_JITTER_FRACTION = 0.10
RESCHEDULE_JITTER_MAX_SECONDS = 15 * 60
RESCHEDULE_JITTER_MIN_INTERVAL = 120


def _reschedule_jitter(action_code, seconds: int) -> int:
    try:
        if int(action_code) not in RESCHEDULE_JITTER_ACTIONS or int(seconds) < RESCHEDULE_JITTER_MIN_INTERVAL:
            return 0
    except (TypeError, ValueError):
        return 0
    return random.randint(0, min(RESCHEDULE_JITTER_MAX_SECONDS, int(int(seconds) * RESCHEDULE_JITTER_FRACTION)))


def _is_terminal_conflict(exc: requests.HTTPError) -> bool:
    return exc.response is not None and exc.response.status_code in (403, 404, 409)


from core.cancellation import current_stop, check_cancelled, JobCancelled


class JobHeartbeatThread(threading.Thread):
    def __init__(self, hub: HubClient, *, job_id: str, interval_seconds: int = 45):
        super().__init__(daemon=True)
        self.hub = hub
        self.job_id = job_id
        self.interval_seconds = max(10, int(interval_seconds))
        self.cancelled = threading.Event()
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            try:
                self.hub.report_status(self.job_id, status="running", agent=settings.agent_name)
            except requests.HTTPError as exc:
                if _is_terminal_conflict(exc):
                    self.cancelled.set()
                    return
            except Exception:
                logger.debug("Heartbeat update failed for job %s", self.job_id, exc_info=True)


def execute_job_payload(job: dict, sessions: SessionManager, proxy_url: str = "") -> None:
    hub = HubClient()
    job_id = job.get("job_id", "unknown")
    action_code = job.get("action_code", 0)
    account_id = job.get("account_id", "")
    lock_key = job.get("game_account_id") or account_id
    runner_completed = False
    followup_committed = False

    with sessions.get_lock(lock_key):
        heartbeat: JobHeartbeatThread | None = None
        try:
            hub.report_status(job_id, status="running", agent=settings.agent_name)
        except requests.HTTPError as exc:
            if _is_terminal_conflict(exc):
                logger.info("Skipping job %s: status update rejected (%s)", job_id, exc.response.status_code)
                return
            raise

        try:
            logger.info("Running job %s (action=%s, account=%s)", job_id, action_code, account_id)
            hub.report_log(job_id, "info", f"Job started on {settings.agent_name}")
            heartbeat = JobHeartbeatThread(hub, job_id=job_id)
            heartbeat.start()

            runner_cls = get_runner(action_code)
            runner = runner_cls(hub=hub, sessions=sessions, proxy_url=proxy_url)
            token = current_stop.set(heartbeat.cancelled)
            try:
                result = runner.execute(job)
                check_cancelled()
            except JobCancelled:
                heartbeat.stop()
                logger.info("Job %s encerrado pelo Hub", job_id)
                return
            finally:
                current_stop.reset(token)
            runner_completed = True
            heartbeat.stop()

            if result.reschedule_seconds:
                wait_seconds = result.reschedule_seconds + _reschedule_jitter(action_code, result.reschedule_seconds)
                try:
                    hub.reschedule_job(
                        job_id,
                        wait_seconds,
                        inputs=result.reschedule_inputs,
                    )
                    hub.report_log(job_id, "info", f"Rescheduled in {wait_seconds}s")
                except requests.HTTPError as exc:
                    # N-403: the raid itself is over; the hub found no city left to raid in its queue
                    if (getattr(exc.response, "status_code", 0) != 409
                            or not (result.reschedule_inputs or {}).get("_advance_raid")):
                        raise
                    hub.report_log(job_id, "warn", "[Raid] A fila não tem outro alvo disponível. Saque encerrado.")
                followup_committed = True

            try:
                hub.report_status(
                    job_id,
                    status="finished" if result.success else "error",
                    exit_code=0 if result.success else 1,
                    agent=settings.agent_name,
                )
            except requests.HTTPError as exc:
                if _is_terminal_conflict(exc):
                    logger.info("Ignoring terminal status conflict for job %s (%s)", job_id, exc.response.status_code)
                    return
                raise
            logger.info("Job %s completed (success=%s)", job_id, result.success)
        except LoginCooldownActive as exc:
            try:
                if heartbeat is not None:
                    heartbeat.stop()
            except Exception:
                pass
            logger.warning("Job %s: login cooldown ativo â€” reagendando em %ss", job_id, exc.delay_seconds)
            hub.report_log(job_id, "warn", str(exc))
            try:
                hub.reschedule_job(job_id, exc.delay_seconds)
                hub.report_log(job_id, "info", f"Rescheduled in {exc.delay_seconds}s")
                hub.report_status(job_id, status="finished", exit_code=0, agent=settings.agent_name)
            except Exception:
                pass
            return
        except Exception as exc:
            try:
                if heartbeat is not None:
                    heartbeat.stop()
            except Exception:
                pass

            exc_str = str(exc)
            _TRANSIENT = ("timed out", "timeout", "connectionpool", "connection reset",
                          "connection refused", "remotedisconnected", "broken pipe",
                          "eof occurred", "max retries exceeded",
                          # the hub is restarting or renewing a process (N-136)
                          "bad gateway", "service unavailable", "gateway timeout",
                          "502 server error", "503 server error", "504 server error")
            is_network = any(k in exc_str.lower() for k in _TRANSIENT)

            if is_network:
                if runner_completed and followup_committed:
                    logger.warning(
                        "Job %s: rede falhou apos commit do follow-up; evitando reschedule duplicado do job original",
                        job_id,
                    )
                    return
                logger.warning("Job %s: erro de rede transitório (%s) — reagendando em 5min",
                               job_id, type(exc).__name__)
                hub.report_log(job_id, "warn",
                    f"Erro de rede transitório ({type(exc).__name__}): {exc_str[:120]}. "
                    f"Reagendando em 5min.")
                try:
                    hub.reschedule_job(job_id, 5 * 60)
                    hub.report_status(job_id, status="error", exit_code=1, agent=settings.agent_name)
                except Exception:
                    pass
                return  # não re-raise — job vai ser reagendado

            logger.error("Job %s failed: %s", job_id, exc)
            hub.report_log(job_id, "error", exc_str)
            try:
                hub.report_status(job_id, status="error", exit_code=1, agent=settings.agent_name)
            except requests.HTTPError as status_exc:
                if not _is_terminal_conflict(status_exc):
                    raise
            raise
