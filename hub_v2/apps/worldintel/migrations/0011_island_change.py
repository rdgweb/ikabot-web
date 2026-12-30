"""N-440: what the island monitor saw change, one row per notice."""

import django.db.models.deletion
from django.db import migrations, models


def keep_last_week(apps, schema_editor):
    """The notices of the last 7 days are already in the message history: the map starts with them."""
    import json
    import re
    from datetime import timedelta

    from django.utils import timezone

    Audit = apps.get_model("telegram", "MessageAudit")
    Change = apps.get_model("worldintel", "IslandChange")
    rows, seen = [], set()
    for audit in Audit.objects.filter(channel="island_monitor", created_at__gte=timezone.now() - timedelta(days=7)).exclude(
            game_account=None).select_related("game_account"):
        try:
            context = json.loads(audit.context_json or "{}")
        except ValueError:
            continue
        spot = re.search(r"(\d{1,3}):(\d{1,3})", str(context.get("coords") or audit.title or ""))
        text = context.get("changes") or "\n".join(str(audit.body or "").splitlines()[1:])
        key = (audit.game_account_id, spot and spot[0], text, audit.created_at.replace(second=0, microsecond=0))
        if not spot or not isinstance(text, str) or not text.strip() or key in seen:
            continue
        seen.add(key)
        rows.append(Change(game_account=audit.game_account, server_id=audit.game_account.server_id, x=int(spot[1]),
                           y=int(spot[2]), text=text.strip()[:2000], seen_at=audit.created_at))
    Change.objects.bulk_create(rows, batch_size=200)


class Migration(migrations.Migration):

    dependencies = [
        ("telegram", "0021_n104_island_nearest"),
        ("accounts", "0031_n260_hosts_and_n226_reservation"),
        ("worldintel", "0010_target_ignore"),
    ]

    operations = [
        migrations.CreateModel(
            name="IslandChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("server_id", models.CharField(max_length=32)),
                ("x", models.PositiveSmallIntegerField()),
                ("y", models.PositiveSmallIntegerField()),
                ("text", models.TextField()),
                ("seen_at", models.DateTimeField()),
                ("game_account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                   related_name="island_changes", to="accounts.gameaccount")),
            ],
            options={
                "ordering": ["-seen_at"],
                "indexes": [models.Index(fields=["server_id", "seen_at"], name="worldintel__server__b94f13_idx")],
            },
        ),
        migrations.RunPython(keep_last_week, migrations.RunPython.noop),
    ]
