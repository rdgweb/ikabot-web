from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [("worldintel", "0011_island_change")]

    operations = [
        migrations.AlterField(
            model_name="playermark",
            name="kind",
            field=models.CharField(choices=[
                ("multi", "Possível multi conta"), ("pirate_target", "Alvo de pirataria"), ("ip_share", "Compartilhamento de IP"),
                ("ignore_player", "Ignorar jogador"), ("ignore_tag", "Ignorar aliança"), ("ignore_city", "Ignorar cidade"),
                ("friend", "Amigo")], max_length=16),
        ),
    ]
