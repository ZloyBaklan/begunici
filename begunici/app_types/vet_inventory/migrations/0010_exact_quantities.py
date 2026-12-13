from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("vet_inventory", "0009_product_unit_conversion")]

    operations = [
        migrations.AddField(
            model_name="vetproduct", name="exact_package_size",
            field=models.TextField(blank=True, null=True, default=""),
        ),
        migrations.AddField(
            model_name="vetnorm", name="exact_rate",
            field=models.TextField(blank=True, null=True, default=""),
        ),
        migrations.AddField(
            model_name="vetmovement", name="exact_amount",
            field=models.TextField(blank=True, null=True, default=""),
        ),
        migrations.AddField(
            model_name="vetstocklot", name="exact_quantities",
            field=models.JSONField(blank=True, null=True, default=dict),
        ),
    ]
