from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('piracy', '0013_n449_prize'),
    ]

    operations = [
        migrations.AddField(
            model_name='piracyraid',
            name='beaten',
            field=models.BooleanField(blank=True, null=True),
        ),
    ]
