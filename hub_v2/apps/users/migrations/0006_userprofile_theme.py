from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("users", "0005_trialidentity_accountprotection_servicemail")]

    operations = [
        migrations.AddField(model_name="userprofile", name="theme", field=models.CharField(blank=True, default="", max_length=12)),
    ]
