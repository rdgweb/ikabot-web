"""N-418: combat_date held the game's clock (Berlin) as if it were the hub's; it becomes the real moment."""
from zoneinfo import ZoneInfo

from django.db import migrations
from django.utils import timezone

GAME_TZ = ZoneInfo("Europe/Berlin")


def _move(apps, change):
    for name, field in (("CombatReport", "combat_date"), ("BattleIntel", "seen_at")):
        model = apps.get_model("combat", name)
        rows = model._base_manager.exclude(**{field: None}).values_list("pk", field)
        for pk, moment in list(rows):
            model._base_manager.filter(pk=pk).update(**{field: change(moment)})


def forward(apps, schema_editor):
    hub = timezone.get_default_timezone()
    _move(apps, lambda moment: timezone.make_naive(moment, hub).replace(tzinfo=GAME_TZ))


def backward(apps, schema_editor):
    hub = timezone.get_default_timezone()
    _move(apps, lambda moment: timezone.make_naive(moment, GAME_TZ).replace(tzinfo=hub))


class Migration(migrations.Migration):

    dependencies = [("combat", "0007_raid_fleet_policy")]

    operations = [migrations.RunPython(forward, backward)]
