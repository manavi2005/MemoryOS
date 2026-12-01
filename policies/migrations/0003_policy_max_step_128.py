import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("policies", "0002_certification_ai_summary"),
    ]

    operations = [
        migrations.AlterField(
            model_name="policy",
            name="max_step_mib",
            field=models.PositiveIntegerField(
                default=128,
                validators=[
                    django.core.validators.MinValueValidator(64),
                    django.core.validators.MaxValueValidator(8192),
                ],
            ),
        ),
    ]
