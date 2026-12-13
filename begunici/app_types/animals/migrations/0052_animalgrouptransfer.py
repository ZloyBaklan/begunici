import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("animals", "0051_blood_percentage_labels"),
        ("veterinary", "0024_placemovement_separate_act_key"),
    ]

    operations = [
        migrations.CreateModel(
            name="AnimalGroupTransfer",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("from_type", models.CharField(max_length=16)),
                ("to_type", models.CharField(max_length=16)),
                ("transfer_date", models.DateField(db_index=True, default=django.utils.timezone.localdate)),
                ("tag", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                          related_name="group_transfers", to="veterinary.tag")),
            ],
        ),
    ]
