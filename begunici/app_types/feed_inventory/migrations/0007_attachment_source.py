import hashlib

from django.db import migrations, models


def expand_references(apps, schema_editor):
    # Older application code requires a full copy in each revision.
    version = apps.get_model("feed_inventory", "FeedVersion")
    rows = version.objects.using(schema_editor.connection.alias)
    for row in rows.filter(attachment_source__isnull=False).select_related("attachment_source").iterator(chunk_size=1):
        source = row.attachment_source
        if (
            row.content or source.document_id != row.document_id or source.number >= row.number
            or source.attachment_source_id or source.sha256 != row.sha256
            or hashlib.sha256(source.content).hexdigest() != row.sha256
        ):
            raise RuntimeError(f"Не удалось подтвердить вложение FeedVersion #{row.pk}. Откат прерван.")
        rows.filter(pk=row.pk).update(content=source.content, attachment_source_id=None)
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = [("feed_inventory", "0006_feed_calendar_snapshots")]
    operations = [
        migrations.AddField(
            model_name="feedversion", name="attachment_source",
            field=models.ForeignKey(
                to="feed_inventory.feedversion", on_delete=models.PROTECT, null=True,
                editable=False, related_name="+",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, expand_references),
        # Rename only the Python field. The database column stays "content".
        migrations.SeparateDatabaseAndState(state_operations=[
            migrations.RenameField(
                model_name="feedversion", old_name="content", new_name="stored_content",
            ),
            migrations.AlterField(
                model_name="feedversion", name="stored_content",
                field=models.BinaryField(db_column="content", default=bytes, blank=True),
            ),
        ]),
    ]
