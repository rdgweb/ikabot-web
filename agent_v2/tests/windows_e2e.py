"""N-228: the built program, from the installation to the removal, against a small hub on this computer.

    python tests/windows_e2e.py path/to/IkaHubAgente.exe life
    python tests/windows_e2e.py path/to/IkaHubAgente.exe updates path/to/a/newer/IkaHubAgente.exe

It uses its own folder and registry names (IKAHUB_AGENT_HOME) and leaves nothing behind.
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EXE = Path(sys.argv[1]).resolve()
HOME = Path(tempfile.mkdtemp(prefix="ikahub-e2e-")) / "Agente"
os.environ.update({"IKAHUB_AGENT_HOME": str(HOME), "IKAHUB_AGENT_TRIAL": "20", "IKAHUB_AGENT_ASK": "2"})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from windows_app import link, place, setup  # noqa: E402

NODE, KEY, SECOND = str(uuid.uuid4()), "chave-de-teste", str(uuid.uuid4())
AGENT, OTHER = place.Agent(NODE), place.Agent(SECOND)
seen = {"register": [], "heartbeat": 0, "claim": 0, "reports": [], "second": 0}
offer: dict = {}
served = {"file": b"", "cut": False}


class Hub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, value, status=200):
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply(self, data):
        path = self.path.split("?")[0].rstrip("/")
        if path == "/novo.exe":
            self.send_response(200)
            self.send_header("Content-Length", str(len(served["file"])))
            self.end_headers()
            self.wfile.write(served["file"][: len(served["file"]) // 2] if served["cut"] else served["file"])
            self.close_connection = True
            return
        node = self.headers.get("X-Agent-Node-ID")
        if self.headers.get("X-Agent-Token") != KEY or node not in (NODE, SECOND):
            return self.send({"detail": "não"}, 403)
        if node == SECOND:                                   # the other agent of this computer: only counted
            seen["second"] += path.endswith("/jobs/claim")
            return self.send({"jobs": [], "manual": False, "ok": True, "operation_allowed": True, "node_name": "segundo", "active": True, "update": None})
        if path.endswith("/agent/register"):
            seen["register"].append(data.get("agent_version"))
            return self.send({"node_id": NODE, "node_name": "nó de teste", "active": True})
        if path.endswith("/agent/heartbeat"):
            seen["heartbeat"] += 1
        if path.endswith("/jobs/claim"):
            seen["claim"] += 1
            return self.send({"jobs": [], "manual": False})
        if path.endswith("/windows/update"):
            if self.command == "POST":
                seen["reports"].append((data["status"], data["message"]))
                offer.clear()
                return self.send({"ok": True})
            return self.send({"update": dict(offer) or None})
        return self.send({"ok": True, "operation_allowed": True})

    def do_GET(self):
        self.reply({})

    def do_POST(self):
        self.reply(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))


def wait(what, condition, seconds=60):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        if condition():
            print("ok  ", what, flush=True)
            return
        time.sleep(0.3)
    for log in sorted(place.AGENTS.glob("*/logs/*.log")):
        print("---", log.name, "\n", log.read_text(encoding="utf-8", errors="replace")[-3000:])
    raise SystemExit(f"FAIL {what} | {seen}")


def registry(path, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def call(*args):
    return subprocess.run([str(args[0]), *args[1:]], timeout=60, check=False).returncode


def end_processes(ending=""):
    """Only the ones of this test's own folder."""
    query = ("Get-CimInstance Win32_Process -Filter \"name='IkaHubAgente.exe'\" | Where-Object { $_.CommandLine -like '*"
             + HOME.parent.name + "*" + ending + "' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(["powershell", "-NoProfile", "-Command", query], capture_output=True, timeout=40, check=False)


def install(code, number):
    assert call(EXE, "install", "--quiet", "--code", code) == 0
    wait("installed, connected and asking for jobs", lambda: seen["register"] and seen["claim"] and seen["heartbeat"])
    assert seen["register"] == [number], seen


def removers():
    return [p.name for p in Path(tempfile.gettempdir()).glob("ikahub-remover-*")]


def life(code, base, number):
    before = set(removers())
    installed = HOME / place.EXE
    assert call(EXE, "install", "--quiet", "--code", "IKA1-quebrado") == 1 and not HOME.exists(), "a bad code installs nothing"
    install(code, number)
    assert KEY.encode() not in AGENT.link.read_bytes() and link.load(AGENT)["node"] == NODE
    assert registry(setup.RUN_KEY, place.NAME) == f'"{installed}" run' and registry(setup.APPS_KEY, "DisplayVersion") == number
    print("ok   key encrypted, starts with Windows, listed among the programs")

    end_processes()                                          # the computer was switched off
    assert call(installed, "run") == 0                       # what Windows does at the next sign-in
    wait("back after the computer restarts", lambda: len(seen["register"]) == 2)
    end_processes(" work --agent " + NODE)
    wait("the agent alone fell and came back", lambda: len(seen["register"]) == 3)

    assert call(EXE, "install", "--quiet") == 0
    wait("installed again without a code: same node", lambda: len(seen["register"]) == 4)
    assert link.load(AGENT)["node"] == NODE

    assert call(EXE, "install", "--quiet", "--code", code_of(base, SECOND)) == 0
    wait("a second agent on the same computer", lambda: seen["second"])
    assert [agent.id for agent in place.agents()] == [NODE, SECOND] and len(seen["register"]) == 4, "the first one did not notice"
    setup.switch(OTHER, False)
    quiet, first = seen["second"], seen["claim"]
    end_processes()
    assert call(installed, "run") == 0
    wait("switched off stays off after a restart; the other comes back", lambda: len(seen["register"]) == 5 and seen["claim"] > first)
    time.sleep(2)
    assert seen["second"] == quiet
    assert call(EXE, "install", "--quiet", "--code", code_of(base, SECOND)) == 0
    wait("linked again: on, and still two", lambda: seen["second"] > quiet and len(place.agents()) == 2)
    assert setup.forget(OTHER) and [agent.id for agent in place.agents()] == [NODE] and len(seen["register"]) == 5
    print("ok   one agent removed, the other goes on")
    assert call(EXE, "install", "--quiet", "--code", code_of(base, SECOND)) == 0
    wait("both again, for the removal of the program", lambda: OTHER.state.exists() and place.read(OTHER.state).get("state") == "online")

    (HOME / "meu-arquivo.txt").write_text("meu", encoding="utf-8")
    assert call(installed, "uninstall", "--quiet") == 0
    wait("removed", lambda: [p.name for p in HOME.iterdir()] == ["meu-arquivo.txt"])
    assert registry(setup.RUN_KEY, place.NAME) is None and registry(setup.APPS_KEY, "DisplayVersion") is None
    quiet = seen["claim"], seen["second"]
    time.sleep(3)
    assert (seen["claim"], seen["second"]) == quiet, "nothing keeps running"
    assert call(EXE, "guard", "--agent", NODE) == 2, "without a node it ends, it does not stop at an error box"
    wait("the temporary remover is gone too", lambda: not set(removers()) - before, 20)
    print("ok   nothing left running, only the person's own file stayed")


def updates(code, base, number):
    install(code, number)
    assert call(EXE, "install", "--quiet", "--code", code_of(base, SECOND)) == 0
    wait("a second agent", lambda: seen["second"])
    good, newer = EXE.read_bytes(), NEWER.read_bytes()
    target = subprocess.run([str(NEWER), "status", "--out", str(HOME.parent / "newer.json")], timeout=60, check=False)
    assert target.returncode == 0
    following = json.loads((HOME.parent / "newer.json").read_text(encoding="utf-8"))["version"]
    order = {"version": following, "url": base + "/novo.exe"}
    current = lambda: AGENT.version()  # noqa: E731
    broken = b"MZ nada disso"
    for what, body, promised, cut in (("cut in the middle", good, good, True), ("not the published file", broken, good, False),
                                      ("does not open", broken, broken, False)):
        count = len(seen["reports"])
        served.update(file=body, cut=cut)
        offer.update({**order, "id": str(count), "sha256": hashlib.sha256(promised).hexdigest()})
        wait(f"update refused: {what}", lambda: len(seen["reports"]) > count)
    assert {status for status, _ in seen["reports"]} == {"failed"} and current() == number
    assert len(seen["register"]) == 1, "a refused update never stops the agent"

    served.update(file=good, cut=False)                      # opens, but it is the old one: never confirms the new number
    offer.update({**order, "id": "3", "sha256": hashlib.sha256(good).hexdigest()})
    wait("version that does not come up: back to the previous", lambda: len(seen["reports"]) == 4 and len(seen["register"]) >= 3)
    assert seen["reports"][3][0] == "failed" and current() == number

    served.update(file=newer)
    offer.update({**order, "id": "4", "sha256": hashlib.sha256(newer).hexdigest()})
    wait("updated", lambda: len(seen["reports"]) == 5 and seen["reports"][4][0] == "succeeded")
    assert current() == following and seen["register"][-1] == following and registry(setup.APPS_KEY, "DisplayVersion") == following
    assert OTHER.version() == number and place.exe_of(number).exists(), "the other agent keeps its own version"
    before_second = seen["second"]
    wait("and goes on working", lambda: seen["second"] > before_second)
    end_processes()
    assert call(HOME / place.EXE, "run") == 0
    before = len(seen["register"])
    wait("the new version is the one that starts with Windows", lambda: len(seen["register"]) > before and seen["register"][-1] == following)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass                                                 # a program ended in the middle of a request


def code_of(base, node):
    return "IKA1-" + base64.urlsafe_b64encode(json.dumps({"h": base, "n": node, "k": KEY, "a": "teste"}).encode()).decode().rstrip("=")


def main():
    server = Server(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        PART(code_of(base, NODE), base, place.version())
        print("ALL OK")
    finally:
        end_processes()
        if HOME.exists():
            setup.uninstall()
        shutil.rmtree(HOME.parent, ignore_errors=True)


PART = {"life": life, "updates": updates}[sys.argv[2]]
NEWER = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else None
main()
