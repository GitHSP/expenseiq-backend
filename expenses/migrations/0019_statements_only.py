from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("expenses", "0018_account_balance"),
    ]

    operations = [
        migrations.AddField(
            model_name="expense",
            name="pending",
            field=models.BooleanField(default=False),
        ),
        migrations.CreateModel(
            name="StatementsOnly",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("since", models.DateTimeField(auto_now_add=True)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                              related_name="statements_only", to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
