from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef
from django.db.models.functions import Coalesce
from django.utils.dateparse import parse_date

from begunici.app_types.feed_inventory.models import FeedDocument

from .models import ExportDocument, SourceBinding


def feed_expense_choices(day):
    try:
        day = parse_date(str(day)) if day else None
    except ValueError:
        return []
    if not day:
        return []
    ids = FeedDocument.objects.filter(kind="consume", state="posted", date=day).order_by("pk").values_list("pk", flat=True)
    return [(pk, f"Расход кормов № {pk}") for pk in ids]


def validate_consumption(document, header, materials):
    existing = header.get("existing_consumption")
    if not existing:
        return None, None
    expense = FeedDocument.objects.select_for_update().filter(pk=existing, kind="consume", state="posted").first()
    if not expense or expense.date != header["date"]:
        raise ValidationError("Нужен подтверждённый расход кормов за дату выпуска.")
    if not materials:
        raise ValidationError("Укажите фактические строки и количество сырья, отнесённого к этому выпуску.")
    version = expense.versions.first()
    if not version:
        raise ValidationError("У расхода нет сохранённых строк.")
    capacity = defaultdict(Decimal)
    for row in version.payload.get("lines", []):
        if row.get("product") and row.get("unit"):
            capacity[(f"feed:{row['product']}", row["unit"])] += Decimal(str(row["amount"]))
    previous = ExportDocument.objects.filter(
        kind="production", material_consumption=expense, prepared_at__isnull=False,
    ).annotate(operation=Coalesce("root_id", "pk")).exclude(operation=document.root_id or document.pk).exclude(
        Exists(ExportDocument.objects.filter(
            root_id=OuterRef("operation"), pk__gt=OuterRef("pk"), prepared_at__isnull=False,
        )),
    ).values_list("data", flat=True)
    used = defaultdict(Decimal)
    for data in previous:
        for key, unit, quantity in data["material_allocation"]["lines"]:
            used[(key, unit)] += Decimal(quantity)
    mappings = defaultdict(list)
    for binding in SourceBinding.objects.filter(local_key__in={key for key, _ in capacity}, card__active=True,
                                                 unit__active=True).select_related("card", "unit"):
        key = (binding.local_key, binding.source_unit)
        if key in capacity and binding.factor > 0:
            mappings[(binding.card.uid, binding.unit.uid)].append(binding)
    allocation = defaultdict(Decimal)
    for row in materials:
        candidates = mappings[(row["item_id"], row["unit_id"])]
        if len(candidates) != 1:
            raise ValidationError(f'{row["item_name"]}: нужна однозначная связь со строкой списанного расхода.')
        binding, = candidates
        quantity = (row["quantity"] / binding.factor).quantize(Decimal("0.000001"))
        if quantity * binding.factor != row["quantity"]:
            raise ValidationError(f'{row["item_name"]}: количество невозможно точно перевести в единицу расхода.')
        key = (binding.local_key, binding.source_unit)
        allocation[key] += quantity
        if allocation[key] + used[key] > capacity[key]:
            raise ValidationError(f'{row["item_name"]}: распределение превышает доступный расход ({capacity[key] - used[key]:f} {key[1]}).')
    return expense, {"version": version.number, "lines": [[key, unit, str(qty)] for (key, unit), qty in allocation.items()]}


def consumption_current(document):
    if document.kind != "production":
        return True
    if not document.material_consumption_id:
        return not document.data.get("header", {}).get("existing_consumption")
    expense = document.material_consumption
    return expense.state == "posted" and expense.versions.values_list("number", flat=True).first() == (
        document.data.get("material_allocation", {}).get("version")
    ) and expense.date.isoformat() == document.data["header"]["date"]
