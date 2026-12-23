from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0028_market_reserve_pct")]

    operations = [
        migrations.AddField(model_name="gameaccount", name="in_use_elsewhere", field=models.BooleanField(default=False)),
    ]
