from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("veterinary", "0022_veterinarycare_is_obsolete")]
    operations = [
        migrations.RemoveConstraint("barncalculatorprofile", "barn_calculator_number_1_to_4"),
        migrations.AlterField("barncalculatorprofile", "barn_number",
            models.PositiveSmallIntegerField(unique=True, validators=[MinValueValidator(1)], verbose_name="Номер овчарни")),
        migrations.AddConstraint("barncalculatorprofile",
            models.CheckConstraint(check=models.Q(barn_number__gte=1), name="barn_calculator_number_positive")),
        migrations.AddField("barncalculatorprofile", "layout", models.JSONField(default=dict, blank=True)),
        migrations.AddField("barncalculatorprofile", "saved_result", models.JSONField(default=dict, blank=True)),
    ]
