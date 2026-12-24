"""The agent itself, in its own process."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler

from . import link, place

REFUSED_WAIT, OFFLINE_WAIT = 300, 15


def tell(agent: place.Agent, state: str, **more) -> None:
    place.write(agent.state, {"state": state, "version": place.version(), "at": time.time(), **more})


def _log_to_file(agent: place.Agent, name: str) -> None:
    agent.logs.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(agent.logs / name, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)-7s %(name)s — %(message)s", "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if sys.stdout is None:                                   # a windowed program has no console
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _watch(agent: place.Agent, stop: threading.Event) -> None:
    while not stop.wait(1):
        if agent.stop.exists() or agent.pause.exists():
            stop.set()


def main(agent: place.Agent) -> int:
    _log_to_file(agent, "agente.log")
    logger = logging.getLogger("windows")
    try:
        chosen = link.load(agent)
    except link.LinkError as exc:
        tell(agent, "unlinked", message=str(exc))
        return 2
    os.environ.update({"HUB_URL": chosen["hub"], "AGENT_NODE_ID": chosen["node"], "AGENT_TOKEN": chosen["key"],
                       "AGENT_TRANSPORT": "https", "AGENT_NAME": chosen["name"] or "windows", "AGENT_IMAGE": "windows-exe"})
    os.chdir(agent.home)

    import requests

    from core.hub_client import HubClient
    from https_main import run_over_https

    stop = threading.Event()
    threading.Thread(target=_watch, args=(agent, stop), daemon=True).start()
    hub, proxy, node = HubClient(), "", ""
    logger.info("Agent v%s starting", place.version())
    tell(agent, "connecting")
    while not stop.is_set():
        try:
            node = hub.register().get("node_name", "")
            proxy = hub.get_config().get("proxy", "") or ""
            break
        except requests.HTTPError as exc:
            refused = exc.response is not None and exc.response.status_code in (401, 403)
            logger.error("Hub answered %s to the registration", getattr(exc.response, "status_code", "?"))
            tell(agent, "refused" if refused else "offline")
            stop.wait(REFUSED_WAIT if refused else OFFLINE_WAIT)
        except Exception as exc:  # noqa: BLE001 - no network yet: it comes back
            logger.warning("Could not reach the hub (%s); trying again", type(exc).__name__)
            tell(agent, "offline")
            stop.wait(OFFLINE_WAIT)
    if stop.is_set():
        return 0
    tell(agent, "online", node=node)
    place.write(agent.ready, {"version": place.version(), "at": time.time()})
    run_over_https(hub, proxy, stop=stop)
    return 0
