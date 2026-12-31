"""N-441: fills the daily ranking with what the pirate fortress jobs already read (safe to run again)."""
import json
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.jobs.models import Job
from apps.piracy.ranking import record


class Command(BaseCommand):
    help = "Guarda no ranking diário da pirataria o que os jobs da fortaleza já leram."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)

    def handle(self, *args, **options):
        since = timezone.now() - timedelta(days=options["days"])
        jobs = (Job._base_manager.filter(action_code=17, updated_at__gte=since, game_account__isnull=False)
                .select_related("game_account__account__organization").only("inputs_json", "game_account", "updated_at"))
        readings = {}
        for job in jobs.iterator(chunk_size=200):
            inputs = job.inputs_json
            for _ in range(2):
                if isinstance(inputs, str):
                    try:
                        inputs = json.loads(inputs or "{}")
                    except ValueError:
                        inputs = {}
            if not isinstance(inputs, dict) or not inputs.get("piracy_highscore_entries"):
                continue
            at = int(inputs.get("piracy_highscore_updated_at") or 0)
            readings[(at, str(job.game_account_id))] = (job.game_account, {
                "entries": inputs["piracy_highscore_entries"], "updated_at": at,
                "time_left": inputs.get("piracy_highscore_time_left")})
        written = sum(record(*readings[key]) for key in sorted(readings))
        self.stdout.write(f"{len(readings)} leituras, {written} linhas gravadas")
