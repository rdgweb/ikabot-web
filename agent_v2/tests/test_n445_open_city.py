"""N-445: a raid leaves from the city open in the session, so the game is asked which one is open."""
import types
import unittest

import game_client  # noqa: F401 — first: it imports the transport service
from services import resource_transport


class OpenCityTests(unittest.TestCase):
    def client(self, opens=True):
        state = {"city": "101"}

        def get(url, **kw):
            return types.SimpleNamespace(text=f"dataSetForView = {{ currentCityId: {state['city']}, actionRequest: 'abc' }}")

        def post(url, data=None, **kw):
            if opens:
                state["city"] = data["cityId"]
            return types.SimpleNamespace(text="[]")

        return types.SimpleNamespace(session=types.SimpleNamespace(get=get, post=post), _server_url="u", _action_request="t")

    def test_only_true_when_the_game_opened_it(self):
        self.assertTrue(resource_transport.open_city(self.client(), 555))
        self.assertFalse(resource_transport.open_city(self.client(opens=False), "555"))


if __name__ == "__main__":
    unittest.main()
