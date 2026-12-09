from hashlib import sha256

from django.db import migrations


def reserve_previous_prices(apps, schema_editor):
    Document = apps.get_model("one_c", "ExportDocument")
    Identity = apps.get_model("one_c", "OperationIdentity")
    alias = schema_editor.connection.alias
    keys = {}
    documents = Document.objects.using(alias).filter(
        kind="prices", prepared_at__isnull=False,
    ).values("pk", "root_id", "data")
    for row in documents.iterator():
        header = row["data"].get("header", {})
        if not header.get("price_type_id") or not header.get("date"):
            continue
        minute = str(header.get("time") or "00:00:00")[:5]
        payload = "\x1f".join((str(header["price_type_id"]).lower(), str(header["date"]), minute))
        key = sha256(payload.encode()).hexdigest()
        owner = row["root_id"] or row["pk"]
        if keys.setdefault(key, owner) != owner:
            keys[key] = None
    identities = Identity.objects.using(alias)
    for key, owner in keys.items():
        existing, created = identities.get_or_create(kind="prices", key=key, defaults={"operation_id": owner})
        if not created and existing.operation_id is not None and existing.operation_id != owner:
            identities.filter(pk=existing.pk).update(operation_id=None)


def remove_price_slots(apps, schema_editor):
    apps.get_model("one_c", "OperationIdentity").objects.using(schema_editor.connection.alias).filter(kind="prices").delete()


class Migration(migrations.Migration):
    dependencies = [("one_c", "0003_exportdocument_material_consumption_and_more")]
    operations = [migrations.RunPython(reserve_previous_prices, remove_price_slots)]
