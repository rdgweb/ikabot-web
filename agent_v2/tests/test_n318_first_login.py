"""N-318: the first login goes by the account's own route, changes proxy only when the proxy fails, never tries a
refused password twice, and says how the account got in."""

import unittest
from unittest.mock import Mock, patch

import requests

import sessions.game_session_service as service
from game_client.auth.lobby import CREDENTIALS_HINT, LobbyAuthenticator, conflict_message
from game_client.exceptions import LoginError
from runners.discover_characters import DiscoverCharactersRunner
from sessions.session_manager import SessionManager

FIRST, SECOND, NODE = "http://u:segredo1@p1.test:80", "http://u:segredo2@p2.test:80", "http://n:segredo3@node.test:80"


class _Lobby:
    """Stands for the lobby: ``answers`` says, per route, what the login gives."""

    answers: dict = {}
    calls: list = []

    def __init__(self, session, hub, user_agent):
        self.session, self.user = session, {}

    def validate_token(self, token):
        return False

    def authenticate(self, email, password, hint=""):
        _Lobby.calls.append(self.session._proxy_url)
        answer = _Lobby.answers[self.session._proxy_url]
        if isinstance(answer, Exception):
            raise answer
        self.login_source = "password"
        return answer


class RouteTests(unittest.TestCase):
    def setUp(self):
        _Lobby.answers, _Lobby.calls = {}, []
        patcher = patch.object(service, "LobbyAuthenticator", _Lobby)
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, first=(FIRST,), more=(), node=NODE, base_url="http://hub.test"):
        self.hub = Mock(base_url=base_url)
        self.hub.reserve_lobby_proxies.side_effect = lambda account_id, limit, failed=None: {
            "proxies": [{"proxy_url": url} for url in (more if failed else first)]}
        self.logs = []
        svc = service.GameSessionService(SessionManager(), self.hub, node)
        return svc.authenticate_lobby(account_id="a", email="e@example.com", password="minhasenha", user_agent="ua",
                                      log=lambda level, text: self.logs.append(text))

    def test_the_accounts_proxy_comes_before_the_nodes(self):
        _Lobby.answers = {FIRST: "tok"}
        self.assertEqual(self.login()[1], "tok")
        self.assertEqual(_Lobby.calls, [FIRST])

    def test_a_dead_proxy_gives_way_to_the_next_one(self):
        _Lobby.answers = {FIRST: requests.exceptions.ProxyError("Tunnel connection failed"), SECOND: "tok"}
        self.assertEqual(self.login(more=(SECOND,))[1], "tok")
        self.assertEqual(_Lobby.calls, [FIRST, SECOND])
        self.assertFalse([text for text in self.logs if "segredo" in text])

    def test_a_refused_password_is_never_tried_by_another_route(self):
        _Lobby.answers = {FIRST: LoginError("Login rejeitado — credenciais inválidas ou conta bloqueada")}
        with self.assertRaises(LoginError):
            self.login(more=(SECOND,))
        self.assertEqual(_Lobby.calls, [FIRST])

    def test_every_route_down_ends_without_secrets(self):
        down = requests.exceptions.ProxyError(f"Max retries exceeded {FIRST} minhasenha")
        _Lobby.answers = {FIRST: down, SECOND: down, NODE: down}
        with self.assertRaises(LoginError) as caught:
            self.login(more=(SECOND,))
        self.assertEqual(_Lobby.calls, [FIRST, SECOND, NODE])
        self.assertNotIn("segredo", str(caught.exception))
        self.assertNotIn("minhasenha", str(caught.exception))

    def test_without_any_proxy_the_agent_uses_its_own_connection(self):
        _Lobby.answers = {"": "tok"}
        self.assertEqual(self.login(first=(), node="")[1], "tok")

    def test_the_hub_down_waits_instead_of_blaming_the_route(self):
        _Lobby.answers = {FIRST: LoginError("Blackbox: 502 for url: http://hub.test/api/x")}
        with self.assertRaises(service.LoginCooldownActive):
            self.login()
        self.assertEqual(_Lobby.calls, [FIRST])


class _Answer:
    def __init__(self, status, body=None):
        self.status_code, self.body, self.text, self.headers = status, body or {}, str(body), {}

    def json(self):
        return self.body


class SourceTests(unittest.TestCase):
    def authenticator(self, answer):
        session = Mock(spec=["get", "cookies", "headers"])
        session.headers = {}
        session.get.side_effect = answer if isinstance(answer, Exception) else None
        session.get.return_value = answer
        auth = LobbyAuthenticator(session, Mock(), "ua", context={"locale": "pt-BR"})
        auth._fetch_game_ids = Mock(return_value=("a", "b"))
        auth._get_blackbox = Mock(return_value="bb")
        auth._prepare_cookies = Mock()
        auth._post_credentials = Mock(return_value="novo")
        return auth

    def test_token_accepted_refused_and_unanswered(self):
        good = self.authenticator(_Answer(200))
        self.assertEqual(good.authenticate("e", "p", "t"), "t")
        self.assertEqual((good.login_source, good.token_refused), ("token", False))
        for answer, refused in ((_Answer(401), True), (_Answer(503), False), (requests.ConnectionError("x"), False)):
            auth = self.authenticator(answer)
            self.assertEqual(auth.authenticate("e", "p", "t"), "novo")
            self.assertEqual((auth.login_source, auth.token_refused), ("password", refused))

    def test_a_refused_password_is_not_told_as_another_device(self):
        for body in ({"error": "Invalid credentials"}, {"errorTypes": ["CREDENTIALS_INVALID"]}):
            text = conflict_message(_Answer(409, body))
            self.assertIn(CREDENTIALS_HINT, text)
            self.assertTrue(text.startswith("Conflito no login: status=409"))
        self.assertIn("outro aparelho", conflict_message(_Answer(409, {"type": "SESSION_CONFLICT"})))


class RunnerTests(unittest.TestCase):
    def runner(self, accounts):
        runner = object.__new__(DiscoverCharactersRunner)
        runner.hub = Mock()
        runner.hub.get_config.return_value = {"accounts": accounts}
        return runner

    def test_never_uses_the_login_of_another_account(self):
        other = {"id": "outra", "email": "o@example.com", "password": "x"}
        mine = {"id": "a", "email": "e@example.com", "password": "p", "gf_token": "t"}
        self.assertIsNone(self.runner([other])._resolve_credentials("a", {}))
        self.assertEqual(self.runner([other, mine])._resolve_credentials("a", {}),
                         {"email": "e@example.com", "password": "p", "lobby_token": "t"})

    def test_says_how_it_got_in(self):
        runner = self.runner([{"id": "a", "email": "e@example.com", "password": "p", "gf_token": "t"}])
        auth = Mock(login_source="password", token_refused=True, user={"email": "x"})
        auth.fetch_accounts.return_value = [{"id": 1, "server": {"language": "br", "number": 7}, "name": "Argo"}]
        runner.game_sessions = Mock()
        runner.game_sessions.authenticate_lobby.return_value = (auth, "tok")
        logs = []
        runner.log = lambda jid, level, text: logs.append(text)
        self.assertTrue(runner.execute({"job_id": "j", "account_id": "a"}).success)
        self.assertIn("Token do lobby recusado; entrou com e-mail e senha", logs)
        self.assertIn("Autenticação no lobby bem-sucedida (com e-mail e senha)", logs)


if __name__ == "__main__":
    unittest.main()
