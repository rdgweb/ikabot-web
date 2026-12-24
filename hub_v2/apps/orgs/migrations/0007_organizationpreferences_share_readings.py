from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("orgs", "0006_organizationpreferences_miracle_rules")]

    operations = [migrations.AddField("organizationpreferences", "share_readings", models.BooleanField(default=False))]
