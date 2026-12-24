"""Where the program lives: one installation, with one folder for each agent (each node) of this computer.

A custom IKAHUB_AGENT_HOME is a separate installation (tests use it)."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

EXE = "IkaHubAgente.exe"
CUSTOM = os.environ.get("IKAHUB_AGENT_HOME", "").strip()
ROOT = Path(CUSTOM) if CUSTOM else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / "IkaHubAgente"
NAME = "IkaHubAgente" + ("-" + hashlib.sha1(str(ROOT).lower().encode()).hexdigest()[:8] if CUSTOM else "")
VERSIONS, AGENTS = ROOT / "versions", ROOT / "agents"


class Agent:
    """One node linked to this computer. Its id is the node's: linking it again never makes a second one."""

    def __init__(self, node: str):
        self.id = str(uuid.UUID(node))
        self.home = AGENTS / self.id
        self.link, self.current, self.off = self.home / "link.bin", self.home / "current.json", self.home / "off"
        self.logs, self.run = self.home / "logs", self.home / "run"
        self.stop, self.pause, self.state = self.run / "stop", self.run / "pause", self.run / "state.json"
        self.ready, self.guard = self.run / "ready.json", self.run / "guard.json"

    def version(self) -> str:
        return read(self.current).get("version") or version()


def version() -> str:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return (base / "VERSION").read_text(encoding="utf-8").strip()


def exe_of(number: str) -> Path:
    return VERSIONS / number / EXE


def read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write(path: Path, value: dict) -> None:
    """All or nothing: a machine switched off in the middle keeps the previous file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(draft, "w", encoding="utf-8") as handle:
        json.dump(value, handle)
        handle.flush()
        os.fsync(handle.fileno())
    for attempt in range(10):
        try:
            os.replace(draft, path)
            return
        except PermissionError:              # someone is reading it right now
            time.sleep(0.1 * (attempt + 1))
    os.replace(draft, path)


def agents() -> list[Agent]:
    """The oldest first."""
    found = []
    for folder in AGENTS.iterdir() if AGENTS.is_dir() else ():
        try:
            if (folder / "link.bin").exists():
                found.append((folder.stat().st_ctime, Agent(folder.name)))
        except (ValueError, OSError):
            continue
    return [agent for _, agent in sorted(found, key=lambda row: (row[0], row[1].id))]


def newest(*others: str) -> str:
    """The newest version among this program and the ones its agents run."""
    numbers = [version(), *others, *(agent.version() for agent in agents() if exe_of(agent.version()).exists())]
    return max(numbers, key=lambda number: tuple(int(part) for part in number.split(".")))


def installed() -> bool:
    return (ROOT / EXE).exists() and bool(agents())
