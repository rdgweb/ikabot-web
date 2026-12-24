"""Starting, stopping and counting this program's own processes."""
from __future__ import annotations

import ctypes
import os
import subprocess
import time
from pathlib import Path

from . import place

QUIET = 0x08000000                     # CREATE_NO_WINDOW
DETACHED = QUIET | 0x00000200          # + CREATE_NEW_PROCESS_GROUP
_held: list = []


def start(exe: Path, *args: str) -> subprocess.Popen:
    # each start unpacks its own copy instead of borrowing this process' temporary folder
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    return subprocess.Popen([str(exe), *args], env=env, cwd=str(place.ROOT), close_fds=True, creationflags=DETACHED,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def kill(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(int(pid))], creationflags=QUIET, capture_output=True, check=False)


def end(process: subprocess.Popen, grace: float) -> None:
    """Ask first; then end it with what it started (the executable runs as a pair of processes)."""
    limit = time.monotonic() + grace
    while process.poll() is None and time.monotonic() < limit:
        time.sleep(0.3)
    if process.poll() is None:
        kill(process.pid)
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            pass


def only_one(agent: place.Agent) -> bool:
    """True when nobody else is taking care of this agent (kept until this process ends)."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, f"Local\\{place.NAME}-{agent.id}")
    if ctypes.get_last_error() == 183:           # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(ctypes.c_void_p(handle))
        return False
    _held.append(handle)
    return True


def running(agent: place.Agent) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.restype = ctypes.c_void_p
    handle = kernel32.OpenMutexW(0x00100000, False, f"Local\\{place.NAME}-{agent.id}")
    if handle:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    return bool(handle)
