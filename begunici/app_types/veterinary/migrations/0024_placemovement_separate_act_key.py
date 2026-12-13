from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("veterinary", "0023_barn_calculator_layout")]

    operations = [
        migrations.AddField(
            model_name="placemovement",
            name="separate_act_key",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
    ]
