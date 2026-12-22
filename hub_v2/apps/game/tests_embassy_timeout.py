"""An embassy left only with {"timeout": True} (request expired before any reading) has no tag:
the current-snapshot endpoint must answer, not raise KeyError."""
import json
import time

from django.test import TestCase
from rest_framework.test import APIRequestFactory

from apps.accounts.models import Account, GameAccount, Node
from apps.game.api.agent import CurrentSnapshotView
from apps.game.models import AccountSnapshot
from apps.jobs.models import Job


class CurrentSnapshotEmbassyTimeoutTests(TestCase):
    def setUp(self):
        self.node = Node.objects.create(name="node-emb", active=True)
        self.account = Account.objects.create(node=self.node, label="Lobby", email="emb@example.com", password_enc="x")
        self.ga = GameAccount.objects.create(
            account=self.account, lobby_account_id=1, server_id="s1-br", server_language="br", server_number=1, name="Conta",
        )

    def _following_701_job(self):
        # follow_701 is only computed while an alliance job (703) asks to follow the 701 attacks
        Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=703,
                           status="scheduled", inputs_json=json.dumps({"attacks": "701", "alliance_tag": "ABC"}))

    def _get(self, embassy):
        AccountSnapshot.objects.create(account=self.account, game_account=self.ga, cities=[],
                                       base_snapshot={"embassy": embassy})
        request = APIRequestFactory().get("/api/agent/snapshots/current/", {"game_account_id": str(self.ga.pk)})
        request.agent_node_id = str(self.node.pk)
        view = CurrentSnapshotView.as_view(authentication_classes=[], permission_classes=[])
        return view(request)

    def test_expired_request_without_tag_does_not_raise(self):
        self._following_701_job()
        response = self._get({"request": {"at": time.time() - 3600, "sections": ["summary"]}})
        self.assertEqual(response.status_code, 200)
        embassy = response.data["base_snapshot"]["embassy"]
        self.assertTrue(embassy["timeout"])
        self.assertFalse(embassy["follow_701"])

    def test_embassy_with_matching_tag_follows_701(self):
        self._following_701_job()
        response = self._get({"tag": "ABC", "id": "1", "checked": "2026-12-17T10:00:00+00:00"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["base_snapshot"]["embassy"]["follow_701"])
