import uuid
from datetime import timedelta

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def sort_out(apps, schema_editor):
    """What each stored message is for and when it was sent; offers older than what the game keeps are over."""
    from apps.diplomacy.inbox import GAME_KEEPS, game_time, kind_of

    Message = apps.get_model("diplomacy", "DiplomacyMessage")
    rows, old = [], timezone.now() - GAME_KEEPS
    for m in Message._base_manager.all().iterator():
        m.kind = kind_of(m.subject, m.actions_json not in ("", "[]"))
        m.sent_at = game_time(m.game_date) or m.created_at
        m.in_inbox = m.created_at >= old
        if m.kind == "notice" or m.kind == "request" and m.status == "new" and not m.in_inbox:
            m.status = "read" if m.status == "new" else m.status
        rows.append(m)
    Message._base_manager.bulk_update(rows, ["kind", "sent_at", "in_inbox", "status"], batch_size=200)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0030_n409_lobby_user_and_claim"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("diplomacy", "0005_n377_player_interaction"),
    ]

    operations = [
        migrations.AddField("diplomacymessage", "kind", models.CharField(choices=[("message", "Mensagem"), ("circular", "Circular da aliança"), ("request", "Pedido"), ("notice", "Aviso")], db_index=True, default="message", max_length=10)),
        migrations.AddField("diplomacymessage", "sent_at", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("diplomacymessage", "in_inbox", models.BooleanField(default=True)),
        migrations.AddField("diplomacymessage", "archived", models.BooleanField(default=False)),
        migrations.CreateModel(
            name="DiplomacyReply",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("player_id", models.CharField(max_length=32)),
                ("player_name", models.CharField(blank=True, default="", max_length=255)),
                ("content", models.TextField()),
                ("job_id", models.UUIDField(blank=True, null=True)),
                ("state", models.CharField(choices=[("queued", "Na fila"), ("sent", "Enviada"), ("failed", "Não enviada"), ("unknown", "Sem confirmação")], default="queued", max_length=8)),
                ("game_account", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="diplomacy_replies", to="accounts.gameaccount")),
                ("sent_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["created_at"]},
        ),
        migrations.CreateModel(
            name="FriendsSnapshot",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("friends", models.JSONField(default=list)),
                ("read_at", models.DateTimeField()),
                ("game_account", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="friends_snapshot", to="accounts.gameaccount")),
            ],
            options={"abstract": False},
        ),
        migrations.RunPython(sort_out, migrations.RunPython.noop),
    ]
