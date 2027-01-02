from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0031_n260_hosts_and_n226_reservation"),
        ("worldintel", "0013_n453_friend_tag"),
    ]

    operations = [
        migrations.AddField(
            model_name="playermark",
            name="accounts",
            field=models.ManyToManyField(blank=True, related_name="+", to="accounts.gameaccount"),
        ),
        migrations.AddField(
            model_name="playermark",
            name="rules",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
