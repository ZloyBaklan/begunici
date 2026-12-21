from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("veterinary", "0024_placemovement_separate_act_key")]

    operations = [
        migrations.AddField(
            model_name="tag",
            name="imported_litter_size",
            field=models.PositiveSmallIntegerField(editable=False, null=True),
        ),
        migrations.AddConstraint(
            model_name="tag",
            constraint=models.CheckConstraint(
                condition=models.Q(imported_litter_size__gte=1),
                name="tag_imported_litter_size_positive",
            ),
        ),
    ]
