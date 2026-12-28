"""Job-local cancellation without leaking state into the next job on this worker."""
from contextvars import ContextVar
from threading import Event

current_stop: ContextVar[Event | None] = ContextVar("current_job_stop", default=None)


class JobCancelled(Exception):
    pass


def check_cancelled():
    event = current_stop.get()
    if event is not None and event.is_set() is True:
        raise JobCancelled("Execução encerrada pelo Hub.")
