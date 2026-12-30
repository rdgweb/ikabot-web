"""N-434: the departures by sea, with and without Poseidon's bonus."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0031_n260_hosts_and_n226_reservation"),
        ("game", "0005_dashboardcardpref"),
    ]

    operations = [
        migrations.CreateModel(
            name="SeaDeparture",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("job_id", models.UUIDField(blank=True, null=True)),
                ("kind", models.CharField(max_length=10)),
                ("origin_id", models.CharField(blank=True, default="", max_length=20)),
                ("target_id", models.CharField(blank=True, default="", max_length=20)),
                ("ships", models.PositiveSmallIntegerField(default=0)),
                ("freighters", models.BooleanField(default=False)),
                ("seconds", models.PositiveIntegerField()),
                ("normal_seconds", models.PositiveIntegerField()),
                ("loading_seconds", models.PositiveIntegerField(default=0)),
                ("boosted", models.BooleanField(default=False)),
                ("activated", models.BooleanField(default=False)),
                ("state", models.CharField(blank=True, default="", max_length=12)),
                ("reason", models.CharField(blank=True, default="", max_length=120)),
                ("left_seconds", models.PositiveIntegerField(default=0)),
                ("sailed_at", models.DateTimeField()),
                ("bonus_until", models.DateTimeField(blank=True, null=True)),
                ("game_account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                                   related_name="sea_departures", to="accounts.gameaccount")),
            ],
            options={
                "ordering": ["-sailed_at"],
                "indexes": [models.Index(fields=["game_account", "sailed_at"], name="game_sea_account_time")],
            },
        ),
    ]
