"""N-410: a general market purchase whose job was interrupted goes on in a new job (never twice, never for ever), an
order nobody follows does not stay open, and an old trip does not hold the account's rest."""
import json
from datetime import timedelta

from django.utils import timezone

from apps.accounts.services.rest import put_off_reason
from apps.jobs.models import Job
from apps.jobs.services.recovery import recover_stale_running_jobs

from .follow_up import sweep
from .models import PublicMarketOrder, PublicMarketPurchase
from .tests_n360_seller_refund import SellerRefundTests as _Base


class FollowUpTests(_Base):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.order_id = self._order()

    def order(self):
        return PublicMarketOrder.objects.get(pk=self.order_id)

    def last(self):
        return Job.objects.filter(action_code=812).order_by("-created_at").first()

    def live(self):
        return Job.objects.filter(action_code=812, status__in=("queued", "running", "scheduled")).count()

    def interrupt(self):
        """The agent restarts in the middle of the run."""
        Job.objects.filter(pk=self.last().pk).update(status="running", started_at=self.now - timedelta(minutes=9),
                                                     lease_expires_at=self.now - timedelta(minutes=5))
        recover_stale_running_jobs(node=self.node)

    def leave(self, *, hours, status="error", exit_code=98):
        """What was in production: the last run ended long ago and nothing followed."""
        at = self.now - timedelta(hours=hours)
        Job.objects.filter(pk=self.last().pk).update(status=status, exit_code=exit_code, finished_at=at)
        PublicMarketOrder.objects.filter(pk=self.order_id).update(created_at=at)

    def test_an_interrupted_purchase_goes_on_with_its_trips(self):
        trip = self._buy(self.order_id)
        first = self.last()
        self.interrupt()
        first.refresh_from_db()
        after = self.last()
        self.assertEqual((first.status, first.exit_code, after.status, after.source_job_id), ("cancelled", 98, "scheduled", first.pk))
        inputs = json.loads(after.inputs_json)
        self.assertEqual([(t["purchase_id"], t["amount"], t["total"]) for t in inputs["trips"]], [(trip, 5000, 18000)])
        self.assertEqual((inputs["public_order_id"], self.order().job_id), (self.order_id, after.pk))
        sweep(self.node)
        self.assertEqual(self.live(), 1)

    def test_a_trip_the_run_already_knew_keeps_its_data_and_an_ended_one_is_out(self):
        gone, trip = self._buy(self.order_id, seller=1), self._buy(self.order_id, seller=2)
        PublicMarketPurchase.objects.filter(pk=gone).update(status="delivered")
        job = self.last()
        job.inputs_json = json.dumps({**json.loads(job.inputs_json), "trips": [
            {"purchase_id": gone, "baseline": 1}, {"purchase_id": trip, "baseline": 777, "amount": 5000}]})
        job.save()
        self.interrupt()
        self.assertEqual([(t["purchase_id"], t["baseline"]) for t in json.loads(self.last().inputs_json)["trips"]], [(trip, 777)])

    def test_it_stops_after_three_interrupted_runs_in_a_row(self):
        for _ in range(4):
            self.interrupt()
        self.assertEqual((self.live(), self.order().status, self.order().reason), (0, "stopped", "acompanhamento interrompido"))

    def test_an_order_left_long_ago_closes_and_its_old_trip_no_longer_counts(self):
        trip = self._buy(self.order_id)
        old = self.now - timedelta(days=3)
        PublicMarketPurchase.objects.filter(pk=trip).update(bought_at=old, arrival_at=old + timedelta(hours=3))
        self.leave(hours=72)
        sweep(self.node)
        purchase = PublicMarketPurchase.objects.get(pk=trip)
        self.assertEqual((self.order().status, purchase.status, self.live()), ("stopped", "failed", 0))
        self.assertIn("não conferida", purchase.note)
        PublicMarketOrder.objects.update(finished_at=old)                    # the plan asks again: a new order, with a job
        self.assertNotEqual(self._order(), self.order_id)
        self.assertEqual(self.live(), 1)

    def test_an_order_left_a_while_ago_goes_on(self):
        self.leave(hours=2)
        sweep(self.node)
        self.assertEqual((self.live(), self.order().status), (1, "open"))

    def test_a_cancelled_job_cancels_the_order(self):
        self.leave(hours=1, status="cancelled", exit_code=None)
        sweep(self.node)
        self.assertEqual((self.live(), self.order().status), (0, "cancelled"))

    def test_nothing_is_touched_while_a_job_follows_or_has_just_ended(self):
        PublicMarketOrder.objects.update(created_at=self.now - timedelta(hours=1))
        self.assertEqual(sweep(self.node), 0)
        Job.objects.filter(pk=self.last().pk).update(status="finished", finished_at=self.now - timedelta(minutes=2))
        self.assertEqual((sweep(self.node), self.live()), (0, 0))

    def test_the_rest_waits_only_for_a_trip_really_on_its_way(self):
        trip = PublicMarketPurchase.objects.filter(pk=self._buy(self.order_id))
        self.assertEqual(put_off_reason(self.ga, self.now, 4)[0], "compra do mercado a caminho")
        trip.update(arrival_at=self.now - timedelta(hours=1))
        self.assertEqual(put_off_reason(self.ga, self.now, 4)[0], "compra do mercado a caminho")
        trip.update(arrival_at=self.now - timedelta(hours=7))
        self.assertEqual(put_off_reason(self.ga, self.now, 4)[0], "")


for _name in [n for n in dir(_Base) if n.startswith("test_")]:      # the shared setup, not its tests again
    setattr(FollowUpTests, _name, None)
del _Base
