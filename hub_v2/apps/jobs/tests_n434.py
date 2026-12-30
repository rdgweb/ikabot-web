"""N-434: Poseidon stays for the raid that sails for long; shipments keep it otherwise."""
import json

from django.test import TestCase

from apps.accounts.models import Account, GameAccount, Node
from apps.jobs.models import Job
from apps.jobs.services.dispatch import build_payload
from apps.orgs.services import default_organization
from apps.orgs.services import preferences_of

POSEIDON, HERMES = "Templo de Poseidon", "Templo de Hermes"


class PoseidonForTheRaidTest(TestCase):
    def setUp(self):
        self.node = Node.objects.create(name="n434")
        self.account = Account.objects.create(label="n434", node=self.node)
        self.ga = GameAccount.objects.create(account=self.account, lobby_account_id=1, name="Capitão", server_id="s78-br",
                                             server_number=78, server_language="br")
        self.rule(troop=[POSEIDON])

    def rule(self, troop):
        prefs = preferences_of(self.account.organization or default_organization())
        prefs.miracle_rules = {"independent_miracles": True, "speed_on_shipments": True,
                               "shipment_miracles": [POSEIDON, HERMES], "troop_miracles": troop, "fleet_miracles": []}
        prefs.save()

    def job(self, code, status="scheduled", **inputs):
        return Job.objects.create(account=self.account, game_account=self.ga, node=self.node, action_code=code, status=status,
                                  inputs_json=json.dumps(inputs))

    def shipment_miracles(self):
        return build_payload(self.job(2, status="queued"))["miracle_rules"]["speed_miracles"]

    def test_without_a_raid_the_shipment_may_ask_both(self):
        self.assertEqual(self.shipment_miracles(), [POSEIDON, HERMES])

    def test_a_long_raid_keeps_poseidon_and_leaves_hermes(self):
        self.job(1008, _travel_seconds=12407, _phase="wait_movements")
        self.assertEqual(self.shipment_miracles(), [HERMES])

    def test_a_raid_that_has_not_sailed_yet_also_keeps_it(self):
        self.job(1008)
        self.assertEqual(self.shipment_miracles(), [HERMES])

    def test_a_raid_next_door_a_paused_or_a_finished_one_do_not(self):
        self.job(1008, _travel_seconds=353, _phase="check_battle")
        self.job(1008, raid_paused=True)
        self.job(1008, status="finished", _travel_seconds=12407)
        self.assertEqual(self.shipment_miracles(), [POSEIDON, HERMES])

    def test_only_when_the_raid_is_allowed_to_use_it(self):
        self.job(1008, _travel_seconds=12407)
        self.rule(troop=[HERMES])
        self.assertEqual(self.shipment_miracles(), [POSEIDON, HERMES])

    def test_the_raid_itself_still_receives_its_miracles(self):
        raid = self.job(1008, _travel_seconds=12407)
        self.assertEqual(build_payload(raid)["miracle_rules"]["troop_miracles"], [POSEIDON])
