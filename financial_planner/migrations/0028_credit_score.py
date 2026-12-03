from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("financial_planner", "0027_card_strategy"),
    ]

    operations = [
        migrations.CreateModel(
            name="CreditScore",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("bureau", models.CharField(choices=[("equifax", "Equifax (Borrowell)"), ("transunion", "TransUnion (Credit Karma)")],
                                            max_length=12)),
                ("score", models.PositiveSmallIntegerField()),
                ("as_of", models.DateField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                           related_name="credit_scores", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-as_of", "-id"]},
        ),
    ]
