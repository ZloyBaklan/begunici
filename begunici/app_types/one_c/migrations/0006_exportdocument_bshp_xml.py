from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("one_c", "0005_adjustmentreview_and_more")]

    operations = [
        migrations.AddField(
            model_name="exportdocument",
            name="bshp_xml",
            field=models.BinaryField(default=bytes, blank=True, editable=False),
        ),
    ]
