"""N-301: one agent, two accounts, two real proxies on this machine: who leaves through which."""
import base64
import os
import socket
import threading
import unittest
from collections import defaultdict
from unittest.mock import patch

from core.proxy import StrictProxySession
from game_client.auth.lobby import LobbyAuthenticator
from game_client.exceptions import LoginError
from sessions import game_session_service as module
from sessions.game_session_service import GameSessionService, LoginCooldownActive
from sessions.session_manager import SessionManager


class Proxy:
    """Writes down every CONNECT it gets (address asked, user given) and answers 502."""

    def __init__(self, name):
        self.name, self.seen = name, []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://{name}:pw@127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(5)
                head = b""
                while b"\r\n\r\n" not in head:
                    piece = connection.recv(4096)
                    if not piece:
                        break
                    head += piece
                lines = head.decode("latin-1").split("\r\n")
                login = next((line.split()[-1] for line in lines if line.lower().startswith("proxy-authorization")), "")
                self.seen.append((lines[0].split()[1] if len(lines[0].split()) > 1 else "", base64.b64decode(login).decode().split(":")[0]))
                connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")


class Hub:
    def __init__(self, table, only_own=False):
        self.table, self.only_own = table, only_own

    def reserve_lobby_proxies(self, *, account_id, **_):
        return {"proxies": [{"proxy_url": url} for url in self.table.get(account_id, [])], "only_own": self.only_own}

    def __getattr__(self, name):
        return lambda *a, **k: {}


class TwoAccountsTests(unittest.TestCase):
    def setUp(self):
        module._own_proxies.clear()
        module._only_own.clear()
        self.a, self.b = Proxy("conta-a"), Proxy("conta-b")
        self.addCleanup(self.a.server.close)
        self.addCleanup(self.b.server.close)
        self.direct = []
        connect, ports = socket.create_connection, {self.a.server.getsockname()[1], self.b.server.getsockname()[1]}

        def watched(address, *args, **kwargs):
            if address[1] not in ports:
                self.direct.append(address)
                raise OSError("direct connection")
            return connect(address, *args, **kwargs)

        import urllib3.util.connection as urllib3_connection
        real = urllib3_connection.create_connection

        def watched_urllib3(address, *args, **kwargs):
            if address[1] not in ports:
                self.direct.append(address)
                raise OSError("direct connection")
            return real(address, *args, **kwargs)

        for target, fake in (("socket.create_connection", watched), ("urllib3.util.connection.create_connection", watched_urllib3)):
            patcher = patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def play(self, service, account, rounds=6):
        """The lobby login, then the game itself with the session of the account, many times."""
        for _ in range(rounds):
            service.sessions.save_game_session(f"mundo-{account}", {"PHPSESSID": account})      # an open game session is checked too
            try:
                service.authenticate_lobby(account_id=account, email=f"{account}@example.com", password="x", user_agent="UA")
            except (LoginError, LoginCooldownActive):
                pass
            try:
                service.get_or_login_game_client(account_id=account, game_account_id=f"mundo-{account}",
                                                 creds={"server": "s1-br", "email": f"{account}@example.com", "password": "x"})
            except (LoginError, LoginCooldownActive, RuntimeError):
                pass

    def together(self, service):
        threads = [threading.Thread(target=self.play, args=(service, account)) for account in ("a", "b")]
        [thread.start() for thread in threads]
        [thread.join(60) for thread in threads]

    def check(self):
        self.assertTrue(self.a.seen and self.b.seen)
        self.assertTrue(any("lobby" in host for host, _ in self.a.seen + self.b.seen))
        self.assertTrue(any(host.startswith("s1-br.") for host, _ in self.a.seen) and any(host.startswith("s1-br.") for host, _ in self.b.seen))
        self.assertEqual({user for _, user in self.a.seen}, {"conta-a"})
        self.assertEqual({user for _, user in self.b.seen}, {"conta-b"})
        self.assertEqual(self.direct, [])

    def test_the_platforms_agent(self):
        with patch.dict(os.environ, {"AGENT_REQUIRE_PROXY": "1"}):
            service = GameSessionService(SessionManager(), Hub({"a": [self.a.url], "b": [self.b.url]}), self.a.url)
            self.play(service, "b")                      # alone, with the node's proxy being the other account's
            self.assertEqual(self.a.seen, [])
            self.together(service)
            self.check()

    def test_an_agent_of_ones_own(self):
        with patch.dict(os.environ, {"AGENT_REQUIRE_PROXY": ""}):
            service = GameSessionService(SessionManager(), Hub({"a": [self.a.url], "b": [self.b.url]}, only_own=True), self.a.url)
            self.play(service, "b")                      # its proxy fails every time: never the other's, never the machine's
            self.assertEqual(self.a.seen, [])
            self.together(service)
            self.check()

    def test_without_a_proxy_it_waits(self):
        for required, only_own in (("1", False), ("", True)):
            module._own_proxies.clear()
            with patch.dict(os.environ, {"AGENT_REQUIRE_PROXY": required}):
                service = GameSessionService(SessionManager(), Hub({}, only_own=only_own), self.a.url)
                with self.assertRaises(LoginCooldownActive):
                    service._candidate_proxy_urls(account_id="b")
        self.assertEqual((self.a.seen, self.direct), ([], []))


if __name__ == "__main__":
    unittest.main()
