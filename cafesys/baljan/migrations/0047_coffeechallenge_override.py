from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("baljan", "0046_cateringorder_allergies"),
    ]

    operations = [
        migrations.AddField(
            model_name="coffeechallenge",
            name="override",
            field=models.BooleanField(
                blank=True,
                choices=[
                    (None, "Automatiskt (räknas från blipp)"),
                    (True, "Klarad"),
                    (False, "Inte klarad"),
                ],
                help_text="Lämna på automatiskt om inte titeln ska ges eller tas bort för hand.",
                null=True,
                verbose_name="klarad (manuellt)",
            ),
        ),
    ]
