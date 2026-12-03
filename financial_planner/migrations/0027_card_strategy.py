from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("financial_planner", "0026_usage_plan"),
    ]

    operations = [
        migrations.CreateModel(
            name="CardStrategy",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("mode", models.CharField(choices=[("avalanche", "Avalanche"), ("usage", "Usage target")],
                                          default="avalanche", max_length=10)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                              related_name="card_strategy", to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
