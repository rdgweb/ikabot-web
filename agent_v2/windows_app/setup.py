"""Install, repair and remove, only in the current user's folders and registry. A node is never created here: each
code names an existing one, so installing again never makes a second node."""
from __future__ import annotations

import filecmp
import os
import shutil
import subprocess
import sys
import time
import winreg
from pathlib import Path

from . import link, place, processes

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall" + "\\" + place.NAME


def _copy(source: Path, target: Path) -> None:
    """The executable may be in use: Windows lets it be renamed, not overwritten."""
    if target.exists() and (os.path.samefile(source, target) or filecmp.cmp(source, target, shallow=False)):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    draft = target.with_suffix(".new")
    shutil.copyfile(source, draft)
    if target.exists():
        old = target.with_name(f"{target.name}.{int(time.time())}.old")
        os.replace(target, old)
        try:
            old.unlink()
        except OSError:
            pass                                  # still running: the next start clears it
    os.replace(draft, target)


def clear_leftovers() -> None:
    for leftover in [*place.ROOT.glob("*.old"), *place.VERSIONS.glob("*/*.old"), *place.VERSIONS.glob("*/*.part"), *place.AGENTS.glob("*/run/*.tmp")]:
        try:
            leftover.unlink()
        except OSError:
            pass


def _register(number: str) -> None:
    command = f'"{place.ROOT / place.EXE}"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, place.NAME, 0, winreg.REG_SZ, command + " run")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, APPS_KEY) as key:
        for name, value in (("DisplayName", "IkaHub Agente"), ("DisplayVersion", number), ("Publisher", "IkaHub"),
                            ("InstallLocation", str(place.ROOT)), ("DisplayIcon", str(place.ROOT / place.EXE)),
                            ("UninstallString", command + " uninstall"), ("QuietUninstallString", command + " uninstall --quiet")):
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)


def note_version(number: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPS_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, number)
    except OSError:
        pass


def halt(*agents: place.Agent, seconds: float = 40) -> None:
    """Ask these agents to stop, all at once, and wait for them."""
    alive = [agent for agent in agents if processes.running(agent)]
    for agent in alive:
        agent.run.mkdir(parents=True, exist_ok=True)
        agent.stop.write_text("stop", encoding="utf-8")
    limit = time.monotonic() + seconds
    while any(processes.running(agent) for agent in alive) and time.monotonic() < limit:
        time.sleep(0.3)
    for agent in alive:
        pid = place.read(agent.guard).get("pid")
        if pid and processes.running(agent):        # stuck: end it with what it started, or its files stay in use
            processes.kill(pid)
            time.sleep(1)


def begin(agent: place.Agent) -> None:
    exe = place.exe_of(agent.version())
    processes.start(exe if exe.exists() else place.ROOT / place.EXE, "guard", "--agent", agent.id)


def begin_all() -> None:
    """Every agent that was not switched off by the person and is not running yet."""
    for agent in place.agents():
        if not agent.off.exists() and not processes.running(agent):
            begin(agent)


def install(code: str = "") -> list[place.Agent]:
    """With a code: add its node, or link it again when it is already here. Without: repair, with the same nodes."""
    chosen = link.parse(code) if code.strip() else None
    agents = [place.Agent(chosen["node"])] if chosen else place.agents()
    if not agents:
        raise link.LinkError("Este computador ainda não está ligado a um nó.")
    halt(*agents)
    number, own = place.newest(), place.version()
    _copy(Path(sys.executable), place.exe_of(own))
    if own == number or not (place.ROOT / place.EXE).exists():
        _copy(Path(sys.executable), place.ROOT / place.EXE)
    for agent in agents:
        if chosen:
            link.save(agent, chosen)
        place.write(agent.current, {"version": number})
        for path in (agent.stop, agent.ready, agent.state, agent.off):
            path.unlink(missing_ok=True)
    _register(number)
    clear_leftovers()
    for agent in agents:
        begin(agent)
    return agents


def switch(agent: place.Agent, on: bool) -> None:
    """Off stays off after the computer restarts, until the person turns it on."""
    if on:
        agent.off.unlink(missing_ok=True)
        if not processes.running(agent):
            begin(agent)
    else:
        agent.off.write_text("off", encoding="utf-8")
        halt(agent)
        agent.state.unlink(missing_ok=True)


def _erase(path: Path) -> bool:
    for attempt in range(20):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if not path.exists():
            return True
        time.sleep(0.5)
    return False


def forget(agent: place.Agent) -> bool:
    """Takes only this agent out of the computer: its key, version and log."""
    halt(agent)
    return _erase(agent.home)


def _forget() -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, place.NAME)
    except OSError:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, APPS_KEY)
    except OSError:
        pass


REMOVER = "ikahub-remover-"
# only what this program writes: anything else someone left in the folder stays
OWN = ("agents", "versions", place.EXE)


def uninstall() -> bool:
    """Stops every agent, forgets the keys and deletes the program. True when nothing of it was left."""
    halt(*place.agents())
    _forget()
    clean = [_erase(place.ROOT / name) for name in OWN]
    clear_leftovers()
    try:
        place.ROOT.rmdir()
    except OSError:
        pass
    return all(clean)


def erase_remover() -> None:
    """The temporary copy that removed the program goes too, a few seconds after it ends."""
    folder = Path(sys.executable).parent
    if getattr(sys, "frozen", False) and folder.name.startswith(REMOVER):
        subprocess.Popen(f'cmd /c ping -n 5 127.0.0.1 >nul & rd /s /q "{folder}"', cwd=str(folder.parent), close_fds=True,
                         creationflags=processes.DETACHED)


def uninstall_from_outside(quiet: bool) -> int:
    """A program cannot delete its own file: a temporary copy does it."""
    import tempfile

    folder = Path(tempfile.mkdtemp(prefix=REMOVER))
    copy = folder / place.EXE
    shutil.copyfile(sys.executable, copy)
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    subprocess.Popen([str(copy), "remove", *(["--quiet"] if quiet else [])], env=env, cwd=str(folder), close_fds=True,
                     creationflags=processes.DETACHED)
    return 0
