"""The agent over HTTPS only: used by the container and by the Windows program (N-228)."""
from __future__ import annotations

import logging
import signal
import threading

import https_worker
import runtime
from core.config import settings
from core.heartbeat import HeartbeatThread
from core.hub_client import HubClient
from services.manual_control import start_manual_control

logger = logging.getLogger(__name__)


def run_over_https(hub, proxy_url: str = "", stop: threading.Event | None = None) -> None:
    logger.info("Transport: HTTPS only (no broker)")
    heartbeat = HeartbeatThread(hub, proxy_url=proxy_url)
    heartbeat.start()
    current_proxy = lambda: heartbeat.proxy_url or proxy_url  # noqa: E731
    channel = https_worker.HttpsManualChannel(HubClient())     # its own connection to the hub
    start_manual_control(sessions=runtime.sessions, hub=hub, proxy_url=current_proxy, channel=channel)

    stop = stop or threading.Event()

    def shutdown(sig, frame):
        logger.info("Shutting down...")
        stop.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        https_worker.run(hub=HubClient(), sessions=runtime.sessions, proxy_url=current_proxy,
                         max_parallel=settings.max_parallel, channel=channel, stop=stop)
    finally:
        heartbeat.stop()
