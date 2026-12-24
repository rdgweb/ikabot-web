"""IkaHubAgente.exe: with no arguments, the window; the others are used by Windows, by the program itself and by scripts."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from windows_app import link, place, processes  # noqa: E402

COMMANDS = ("open", "install", "uninstall", "remove", "run", "guard", "work", "check", "status")


def newer_window(options) -> bool:
    """The file the shortcuts point at is the one first installed: the newest version of the program shows the window."""
    number = place.newest()
    if number == place.version() or not place.exe_of(number).exists() or not getattr(sys, "frozen", False):
        return False
    processes.start(place.exe_of(number), "open", *(["--code", options.code] if options.code else []))
    return True


def check() -> int:
    """A new version proves here that it can start, before it replaces anything."""
    import https_main  # noqa: F401
    from core.runner_registry import get_runner

    return 0 if get_runner(1) else 1


def background(command: str, node: str) -> int:
    from windows_app import setup

    if command == "run":                             # what Windows starts at sign-in
        setup.begin_all()
        return 0
    if command == "check":
        return check()
    from windows_app import guard, work

    return (guard if command == "guard" else work).main(place.Agent(node))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="IkaHubAgente")
    parser.add_argument("command", nargs="?", default="open", choices=COMMANDS)
    parser.add_argument("--code", default="")
    parser.add_argument("--agent", default="")
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--out", default="")
    options = parser.parse_args(argv)
    if options.command in ("run", "guard", "work", "check"):
        try:
            return background(options.command, options.agent)
        except Exception:  # noqa: BLE001 - nobody is looking: a windowed program would stop at an error box
            import logging

            logging.getLogger("windows").exception("%s failed", options.command)
            return 1
    if options.command == "status":
        value = {"installed": place.installed(), "version": place.version(), "agents": [
            {**place.read(agent.state), "id": agent.id, "running": processes.running(agent), "off": agent.off.exists(), "version": agent.version()}
            for agent in place.agents()]}
        if options.out:
            Path(options.out).write_text(json.dumps(value), encoding="utf-8")
        elif sys.stdout:
            print(json.dumps(value))
        return 0
    from windows_app import setup

    if options.command == "install" and options.quiet:
        try:
            setup.install(options.code)
        except (link.LinkError, OSError) as exc:
            if sys.stderr:
                print(exc, file=sys.stderr)
            return 1
        return 0
    if options.command == "uninstall" and options.quiet:
        return setup.uninstall_from_outside(quiet=True)
    if options.command == "open" and newer_window(options):
        return 0
    try:
        if options.command == "remove" and options.quiet:
            return 0 if setup.uninstall() else 1
        from windows_app import window

        return window.main(options.command, options.code)
    finally:
        if options.command == "remove":
            setup.erase_remover()


if __name__ == "__main__":
    sys.exit(main())
