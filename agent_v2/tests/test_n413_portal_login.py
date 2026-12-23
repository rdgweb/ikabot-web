"""N-413: the login goes through the gameforge.com portal first and through the lobby when the portal gives no token."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from game_client.exceptions import LoginError
from game_client.auth.lobby import CREDENTIALS_PORTAL_LOGIN_URL, LOBBY_LOGIN_URL, LobbyAuthenticator


def answer(status, body=None, headers=None):
    return SimpleNamespace(status_code=status, headers=headers or {}, text=str(body or ""), json=lambda: body if body is not None else {})


class PortalLoginTests(unittest.TestCase):
    def login(self, *answers, valid=True, fresh="caixa-nova"):
        auth = LobbyAuthenticator(requests.Session(), Mock(), "agente")
        auth._request_blackbox = Mock(side_effect=fresh if isinstance(fresh, Exception) else [fresh])
        auth._prepare_cookies = Mock()
        auth.validate_token = Mock(return_value=valid)
        with patch.object(auth.session, "post", side_effect=list(answers)) as post:
            try:
                result = auth._post_credentials("a@example.com", "segredo", "jogo", "ambiente", "caixa")
            except LoginError as exc:
                result = exc
        return result, [(c.args[0], c.kwargs["json"]["blackbox"]) for c in post.call_args_list]

    def test_the_portal_token_is_enough(self):
        result, posts = self.login(answer(201, {"token": "do-portal"}))
        self.assertEqual(result, "do-portal")
        self.assertEqual(posts, [(CREDENTIALS_PORTAL_LOGIN_URL, "caixa")])

    def test_a_refusal_goes_on_to_the_lobby_with_a_new_blackbox(self):
        result, posts = self.login(answer(409, {"message": "x"}), answer(200, {"token": "do-lobby"}))
        self.assertEqual(result, "do-lobby")
        self.assertEqual(posts, [(CREDENTIALS_PORTAL_LOGIN_URL, "caixa"), (LOBBY_LOGIN_URL, "caixa-nova")])

    def test_no_connection_and_no_new_blackbox_still_try_the_lobby(self):
        result, posts = self.login(requests.ConnectionError(), answer(200, {"token": "do-lobby"}), fresh=RuntimeError())
        self.assertEqual((result, posts[1]), ("do-lobby", (LOBBY_LOGIN_URL, "caixa")))

    def test_a_token_the_lobby_refuses_is_not_used(self):
        result, posts = self.login(answer(201, {"token": "ruim"}), answer(200, {"token": "do-lobby"}), valid=False)
        self.assertEqual((result, len(posts)), ("do-lobby", 2))

    def test_a_wrong_password_stops_after_the_two_doors(self):
        result, posts = self.login(answer(403, {}), answer(403, {}))
        self.assertIsInstance(result, LoginError)
        self.assertEqual(len(posts), 2)

    def test_the_log_carries_no_address_nor_token(self):
        with self.assertLogs("game_client.auth.lobby", "WARNING") as log:
            self.login(answer(409, {"message": "a@example.com " + "k" * 40}), answer(200, {"token": "x"}))
        self.assertNotIn("a@example.com", str(log.output))
        self.assertNotIn("k" * 40, str(log.output))


if __name__ == "__main__":
    unittest.main()
