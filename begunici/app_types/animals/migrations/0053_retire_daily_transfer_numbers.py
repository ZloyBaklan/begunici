from django.db import migrations


def retire_daily_transfer_numbers(apps, schema_editor):
    connection = schema_editor.connection
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [5500391026])

    ActNumber = apps.get_model("animals", "ActNumber")
    # Keep the original numbers available for already saved files.
    ActNumber.objects.using(connection.alias).filter(
        source_type="transfer",
        source_key__regex=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}:[0-9]+:[0-9]+$",
    ).update(source_type="transfer_legacy")


class Migration(migrations.Migration):
    dependencies = [("animals", "0052_animalgrouptransfer")]

    operations = [
        migrations.RunPython(retire_daily_transfer_numbers, migrations.RunPython.noop),
    ]
