import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """N-479: the roof colour each user gave to the players of a world."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("manual_control", "0003_session_exit_ip"),
    ]

    operations = [
        migrations.CreateModel(
            name="RoofColors",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("server_id", models.CharField(max_length=40)),
                ("colors", models.JSONField(blank=True, default=dict)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="roof_colors", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "constraints": [models.UniqueConstraint(fields=("user", "server_id"), name="roof_colors_user_server")],
            },
        ),
    ]
