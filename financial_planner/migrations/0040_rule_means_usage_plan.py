"""A saved usage rule now means paying the cards by it: anyone who saved a rule while
the Planner was still on avalanche is switched to the usage plan (as saving one does now)."""
from django.db import migrations


def forwards(apps, schema_editor):
    CardStrategy = apps.get_model("financial_planner", "CardStrategy")
    n = CardStrategy.objects.filter(rule_start__isnull=False).exclude(mode="usage").update(mode="usage")
    if n:
        print(f"\n  Switched to the card usage plan (rule saved): {n}")


class Migration(migrations.Migration):
    dependencies = [("financial_planner", "0039_extra_payments")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
