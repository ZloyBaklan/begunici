from django.db import migrations


def seed(apps, schema_editor):
    products = apps.get_model("inventory", "Product").objects.using(schema_editor.connection.alias)
    code = "discounted-meat"
    name = "Мясо (уценка)"
    if products.filter(name__iexact=name).exclude(code=code).exists():
        raise RuntimeError("В справочнике уже есть «Мясо (уценка)» с другим кодом.")
    products.get_or_create(
        code=code, defaults={"name": name, "category": "meat", "counted": False, "price_unit": "kg"},
    )


class Migration(migrations.Migration):
    dependencies = [("inventory", "0006_product_storefront")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
