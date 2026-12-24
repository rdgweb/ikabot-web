"""N-301: the platform's agent may serve two accounts: none of them ever leaves through the proxy of the other."""
import os
import unittest
from unittest.mock import patch

from sessions import game_session_service as module
from sessions.game_session_service import GameSessionService, LoginCooldownActive


class _Hub:
    def __init__(self, proxies):
        self.proxies = proxies

    def reserve_lobby_proxies(self, *, account_id, **_):
        if self.proxies is None:
            raise ConnectionError("hub")
        return {"proxies": [{"proxy_url": url} for url in self.proxies.get(account_id, [])]}


class SharedAgentTests(unittest.TestCase):
    def setUp(self):
        module._own_proxies.clear()

    def service(self, proxies):
        return GameSessionService(None, _Hub(proxies), "http://de-a:1")

    def test_each_account_only_through_its_own(self):
        with patch.dict(os.environ, {"AGENT_REQUIRE_PROXY": "1"}):
            service = self.service({"a": ["http://de-a:1"], "b": ["http://de-b:2"]})
            self.assertEqual(service._candidate_proxy_urls(account_id="b"), ["http://de-b:2"])
            service.hub.proxies = None                                  # the hub does not answer: the last ones known
            self.assertEqual(service._candidate_proxy_urls(account_id="b"), ["http://de-b:2"])
            with self.assertRaises(LoginCooldownActive):                # nothing known: it waits, never the other's proxy
                service._candidate_proxy_urls(account_id="c")

    def test_an_agent_of_ones_own_keeps_the_nodes_proxy(self):
        with patch.dict(os.environ, {"AGENT_REQUIRE_PROXY": ""}):
            self.assertEqual(self.service({})._candidate_proxy_urls(account_id="b"), ["http://de-a:1"])


if __name__ == "__main__":
    unittest.main()
