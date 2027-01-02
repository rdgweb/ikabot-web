from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('piracy', '0014_n458_beaten'),
    ]

    operations = [
        migrations.AddField(
            model_name='piracycolony',
            name='supply',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='piracycolony',
            name='town_name',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
        migrations.AddField(
            model_name='piracycolony',
            name='gone_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
