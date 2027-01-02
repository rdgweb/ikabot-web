from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('piracy', '0015_n470_climb'),
    ]

    operations = [
        migrations.AddField(
            model_name='piracycolony',
            name='razed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='piracyprize',
            name='missions',
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
