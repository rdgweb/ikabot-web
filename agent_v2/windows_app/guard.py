"""Keeps the agent running and applies the updates asked for on the hub.

An update only becomes the installed version after its file matches the hash the hub gave, it starts, and its agent
registers on the hub. Anything less (power cut, bad download, a version that does not start) leaves the previous one.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import time
from urllib.parse import urlsplit

import requests

from . import link, place, processes, setup
from .work import _log_to_file

logger = logging.getLogger("windows.guard")
ASK_EVERY = float(os.environ.get("IKAHUB_AGENT_ASK") or 30)
WAITS = (5, 15, 60, 300)
STEADY = 600
TRIAL = float(os.environ.get("IKAHUB_AGENT_TRIAL") or 180)
RELEASES = "/rdgweb/ikabot-web/releases/download/"
MAX_BYTES = 200_000_000


class UpdateError(Exception):
    pass


def _numbers(version: str) -> tuple[int, ...]:
    if not re.fullmatch(r"\d+\.\d+\.\d+", version or ""):
        raise UpdateError("Versão inválida.")
    return tuple(int(part) for part in version.split("."))


def allowed(url: str, hub: str) -> bool:
    """The published release, or this same computer when the hub is on it (development)."""
    address, home = urlsplit(url), urlsplit(hub)
    if address.scheme == "https" and address.hostname == "github.com" and address.path.startswith(RELEASES) and not address.port:
        return True
    return home.hostname in link.LOCAL and address.hostname in link.LOCAL


def matches(path, expected: str) -> bool:
    """Another agent of this computer already brought this version."""
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == expected
    except OSError:
        return False


def fetch(update: dict, hub: str, installed: str, get=requests.get):
    number, expected = str(update.get("version") or ""), str(update.get("sha256") or "").lower()
    if _numbers(number) <= _numbers(installed):
        raise UpdateError("A versão pedida não é mais nova que a instalada.")
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not allowed(str(update.get("url") or ""), hub):
        raise UpdateError("O pedido de atualização não é de uma versão publicada.")
    target = place.exe_of(number)
    if matches(target, expected):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    draft, digest, size = target.with_suffix(f".{os.getpid()}.part"), hashlib.sha256(), 0
    try:
        with get(update["url"], stream=True, timeout=(15, 60)) as response, open(draft, "wb") as handle:
            response.raise_for_status()
            for block in response.iter_content(1 << 20):
                size += len(block)
                if size > MAX_BYTES:
                    raise UpdateError("O arquivo é maior que o esperado.")
                digest.update(block)
                handle.write(block)
            handle.flush()
            os.fsync(handle.fileno())
        if digest.hexdigest() != expected:
            raise UpdateError("O arquivo baixado não confere com o publicado.")
        os.replace(draft, target)
    except (requests.RequestException, OSError) as exc:
        raise UpdateError(f"Não foi possível baixar a versão ({type(exc).__name__}).") from exc
    finally:
        draft.unlink(missing_ok=True)
    return target


def starts(exe) -> bool:
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    try:
        return subprocess.run([str(exe), "check"], env=env, creationflags=processes.QUIET, timeout=120, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class Guard:
    def __init__(self, agent: place.Agent):
        self.agent, self.link = agent, link.load(agent)
        self.worker = None
        self.started = 0.0
        self.failures = 0
        self.http = requests.Session()
        self.http.headers.update({"X-Agent-Token": self.link["key"], "X-Agent-Node-ID": self.link["node"]})

    def installed(self) -> str:
        return self.agent.version()

    def start(self, number: str) -> None:
        self.agent.ready.unlink(missing_ok=True)
        self.worker, self.started = processes.start(place.exe_of(number), "work", "--agent", self.agent.id), time.monotonic()

    def stop(self, grace: float = 20) -> None:
        if self.worker is None:
            return
        self.agent.pause.write_text("pause", encoding="utf-8")
        processes.end(self.worker, grace)
        self.agent.pause.unlink(missing_ok=True)
        self.worker = None

    def ask(self) -> dict:
        try:
            response = self.http.get(self.link["hub"] + "/api/agent/windows/update/", params={"version": self.installed()}, timeout=15)
            response.raise_for_status()
            return response.json().get("update") or {}
        except (requests.RequestException, ValueError, AttributeError):
            return {}

    def tell(self, update: dict, status: str, message: str) -> None:
        for wait in (0, 5, 15):
            time.sleep(wait)
            try:
                self.http.post(self.link["hub"] + "/api/agent/windows/update/",
                               json={"id": update.get("id"), "status": status, "message": message}, timeout=15).raise_for_status()
                return
            except requests.RequestException:
                continue

    def apply(self, update: dict) -> bool:
        before, number = self.installed(), str(update.get("version") or "")
        logger.info("Updating %s -> %s", before, number)
        try:
            exe = fetch(update, self.link["hub"], before)
            if not starts(exe):
                raise UpdateError("A versão nova não abriu neste computador.")
        except UpdateError as exc:
            logger.error("Update refused: %s", exc)
            self.tell(update, "failed", str(exc))
            return False
        self.stop()
        self.start(number)
        limit = time.monotonic() + TRIAL
        while time.monotonic() < limit and self.worker.poll() is None and not self.agent.stop.exists():
            if place.read(self.agent.ready).get("version") == number:
                place.write(self.agent.current, {"version": number, "previous": before})
                setup.note_version(place.newest())
                self.failures = 0
                logger.info("Version %s confirmed", number)
                self.tell(update, "succeeded", f"Versão {number} em execução.")
                self.tidy()
                return True
            time.sleep(1)
        logger.error("Version %s did not register; going back to %s", number, before)
        self.stop(5)
        self.start(before)
        self.tell(update, "failed", f"A versão {number} não conectou; a {before} continua em execução.")
        return False

    def tidy(self) -> None:
        """Keeps what any agent of this computer runs or may go back to, and what one of them has just brought."""
        keep = {place.version()}
        for agent in place.agents():
            keep.update((agent.version(), place.read(agent.current).get("previous")))
        for folder in place.VERSIONS.iterdir():
            if folder.is_dir() and folder.name not in keep and time.time() - folder.stat().st_mtime > 3600:
                shutil.rmtree(folder, ignore_errors=True)

    def run(self) -> int:
        self.start(self.installed())
        asked, again = time.monotonic(), 0.0
        while not self.agent.stop.exists():
            now = time.monotonic()
            if self.worker.poll() is not None:
                if not again:
                    self.failures = 1 if now - self.started > STEADY else self.failures + 1
                    again = now + WAITS[min(self.failures, len(WAITS)) - 1]
                    logger.warning("The agent stopped (%s); starting again in %ds", self.worker.returncode, again - now)
                elif now >= again:
                    again = 0.0
                    self.start(self.installed())
            if now - asked >= ASK_EVERY:
                asked = now
                update = self.ask()
                if update:
                    self.apply(update)
                    again = 0.0
            time.sleep(1)
        processes.end(self.worker, 20)
        return 0


def main(agent: place.Agent) -> int:
    _log_to_file(agent, "programa.log")
    if not processes.only_one(agent):
        return 0
    agent.run.mkdir(parents=True, exist_ok=True)
    for path in (agent.stop, agent.pause):
        path.unlink(missing_ok=True)
    place.write(agent.guard, {"pid": os.getpid()})
    setup.clear_leftovers()
    try:
        return Guard(agent).run()
    except link.LinkError as exc:
        logger.error("%s", exc)
        return 2
    finally:
        agent.stop.unlink(missing_ok=True)
