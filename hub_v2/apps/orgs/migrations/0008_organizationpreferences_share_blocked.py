from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orgs", "0007_organizationpreferences_share_readings")]

    operations = [migrations.AddField("organizationpreferences", "share_blocked", models.BooleanField(default=False))]
