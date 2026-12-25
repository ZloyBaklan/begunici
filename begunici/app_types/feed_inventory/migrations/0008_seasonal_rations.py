from decimal import Decimal

from django.db import migrations, models
from django.utils import timezone


# Natalia's 27.04.2026 table: GOST adults A/H, crossbred young J/R.
# Grams per head per day. Milk and grazing are outside the stock ledger.
PRODUCTS = (
    ("Сенаж",), ("Сено",), ("Комбикорм КК-60", "Комбикорм"),
    ("Овёс КК-65", "Овёс фуражный"), ("Соль глыба",), ("Премикс овец и ягнят",),
)
GRAMS = {
    "winter_makers": (3000, 1000, 600, 200, 50, 50),
    "winter_ewes": (2000, 1000, 500, 200, 50, 50),
    "winter_11": (0, 200, 150, 0, 0, 0),
    "winter_21": (0, 600, 300, 0, 5, 0),
    "winter_31": (0, 800, 400, 0, 5, 5),
    "winter_41": (0, 1000, 600, 0, 5, 5),
    "winter_over": (0, 1200, 500, 0, 5, 5),
    "summer_makers": (0, 3000, 500, 200, 50, 50),
    "summer_ewes": (0, 800, 0, 0, 50, 50),
    "summer_25": (0, 300, 300, 0, 0, 0),
    "summer_36": (0, 0, 400, 0, 5, 5),
    "summer_over": (0, 0, 400, 0, 5, 5),
}


def seed(apps, schema_editor):
    db = schema_editor.connection.alias
    product = apps.get_model("feed_inventory", "FeedProduct")
    norm = apps.get_model("feed_inventory", "FeedNorm")
    config = apps.get_model("feed_inventory", "FeedSettings")
    state = apps.get_model("feed_inventory", "FeedCalendarState")
    first = timezone.localdate().replace(day=1)
    settings, _ = config.objects.using(db).get_or_create(pk=1)
    products = list(product.objects.using(db).filter(plan_product__isnull=True))
    mapped = {}
    for i, names in enumerate(PRODUCTS):
        matches = [p for p in products if p.name.strip().casefold() in {n.casefold() for n in names}]
        if len(matches) != 1 or matches[0].unit != "kg":
            raise RuntimeError(f"Проверьте номенклатуру кормов: {names[0]} (кг).")
        mapped[matches[0].pk] = i
    norm.objects.using(db).bulk_create([
        norm(product_id=p.pk, group=group, per_head=Decimal(row[mapped[p.pk]]) / 1000 if p.pk in mapped else None)
        for p in products for group, row in GRAMS.items()
    ])
    settings.seasonal_from = first
    settings.revision += 1
    settings.save(using=db)
    calendar, _ = state.objects.using(db).get_or_create(pk=1)
    # Rebuild existing day rows with opening and remaining balances, using legacy rates before first.
    day = apps.get_model("feed_inventory", "FeedCalendarDay")
    earliest = day.objects.using(db).order_by("day").values_list("day", flat=True).first()
    calendar.dirty_from = min(calendar.dirty_from or first, first, earliest or first)
    calendar.revision += 1
    calendar.save(using=db)


class Migration(migrations.Migration):
    dependencies = [("feed_inventory", "0007_attachment_source")]
    operations = [
        migrations.AddField(model_name="feedsettings", name="seasonal_from",
                            field=models.DateField(null=True, editable=False)),
        migrations.RunPython(seed),
    ]
