"""N-409: the lobby's own e-mail reaches the hub with the token check that already happens, once, and never breaks a login."""

import unittest
from unittest.mock import Mock

import sessions.game_session_service as service
from game_client.auth.lobby import LobbyAuthenticator, lobby_user
from sessions.session_manager import SessionManager

BODY = {"id": 1, "userId": 2, "gameforgeAccountId": "gf-1", "email": "joao@example.com", "validated": True}
USER = {"email": "joao@example.com", "validated": True, "gameforge_id": "gf-1"}


class _Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def authenticator(answer):
    session = Mock(spec=["get", "cookies", "headers"])
    session.headers = {}
    session.get.return_value = answer
    return LobbyAuthenticator(session, Mock(), "ua", context={"locale": "pt-BR"})


class LobbyUserTests(unittest.TestCase):
    def setUp(self):
        service._REPORTED_USERS.clear()

    def test_the_token_check_keeps_the_user(self):
        auth = authenticator(_Answer(BODY))
        self.assertTrue(auth.validate_token("t"))
        self.assertEqual(auth.user, USER)
        self.assertEqual(auth.session.get.call_count, 1)

    def test_a_good_token_stays_good_whatever_the_body_says(self):
        for body in (ValueError("x"), [], {}, {"email": None}):
            auth = authenticator(_Answer(body))
            self.assertTrue(auth.validate_token("t"))
            self.assertEqual(auth.user, {})
        self.assertFalse(authenticator(_Answer(BODY, 401)).validate_token("t"))
        self.assertEqual(lobby_user({"email": "sem-arroba"}), {})

    def login(self, hub):
        sessions = SessionManager()
        sessions.save_lobby_token("a", "t")
        svc = object.__new__(service.GameSessionService)
        svc.sessions, svc.hub = sessions, hub
        return svc.acquire_lobby_token("a", authenticator(_Answer(BODY)), "e", "p")

    def test_told_once_and_a_failure_never_breaks_the_login(self):
        old = Mock()
        old.report_lobby_user.side_effect = RuntimeError("404")
        self.assertEqual(self.login(old), "t")
        hub = Mock()
        self.login(hub)
        self.login(hub)
        hub.report_lobby_user.assert_called_once_with(account_id="a", **USER)


if __name__ == "__main__":
    unittest.main()
