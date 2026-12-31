import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0031_n260_hosts_and_n226_reservation'),
        ('orgs', '0008_organizationpreferences_share_blocked'),
        ('piracy', '0008_daily_flow'),
    ]

    operations = [
        migrations.CreateModel(
            name='PiracyRank',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('server_id', models.CharField(max_length=32)),
                ('list_at', models.DateTimeField()),
                ('round_ends', models.DateTimeField()),
                ('avatar_id', models.CharField(max_length=32)),
                ('player_name', models.CharField(blank=True, default='', max_length=128)),
                ('city_id', models.CharField(blank=True, default='', max_length=32)),
                ('island_id', models.CharField(blank=True, default='', max_length=32)),
                ('place', models.PositiveIntegerField()),
                ('score', models.PositiveIntegerField()),
                ('read_at', models.DateTimeField()),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='piracy_ranks', to='orgs.organization')),
                ('read_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='accounts.gameaccount')),
            ],
            options={
                'ordering': ['-list_at', 'place'],
                'indexes': [models.Index(fields=['organization', 'server_id', 'round_ends'], name='piracy_rank_round_idx')],
                'constraints': [models.UniqueConstraint(fields=('organization', 'server_id', 'list_at', 'avatar_id'), name='piracy_rank_once')],
            },
        ),
    ]
