"""Batch corrections are append-only; posted source documents stay readable."""
from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Max
from django.utils import timezone

from . import packaging, quantities as q
from .models import VetDocument, VetMovement, VetProduct, VetStockLot, VetVersion
from .unit_conversion import chain, load_conversions, project_lines


def available_lots(product):
    return VetStockLot.objects.filter(product=product, receipt__document__kind="receipt").exclude(
        receipt__document__state="reversed",
    ).select_related("receipt__document")


def correct_lots(user, source, target, ids, *, unit_factor, new_capacity, previous_capacity=None):
    from .services import add_version, audit, balances_exact, conversion_line, record_movement

    try:
        ids = {int(pk) for pk in ids}
    except (ValueError, TypeError):
        raise ValidationError("Проверьте выбранные партии.")
    if not ids:
        raise ValidationError("Выберите партии, которые нужно исправить.")
    lots = list(available_lots(source).filter(pk__in=ids).select_for_update(of=("self",)))
    if {lot.pk for lot in lots} != ids:
        raise ValidationError("Некоторые партии уже изменились. Обновите страницу.")
    stock, packages = balances_exact().get(source.pk, (q.ZERO, Decimal(0)))
    packaging.ensure_lots(source, stock, packages)
    cutoff = VetMovement.objects.aggregate(last=Max("pk"))["last"] or 0
    change = VetDocument.objects.create(kind="unit_change", state="posted", posted_at=timezone.now(),
                                        created_by=user, posted_by=user)
    changes, lines = {}, []
    movement_amounts, movement_packages = defaultdict(q.fraction), defaultdict(Decimal)
    for lot in lots:
        initial = packaging.lot_quantity(lot, "initial")
        remaining = packaging.lot_quantity(lot, "remaining")
        size = packaging.lot_quantity(lot, "capacity")
        old_count = Decimal(packaging.sealed(lot))
        if new_capacity:
            old_size = size or previous_capacity
            if not old_size:
                raise ValidationError("У партии нет сохранённой фасовки. Укажите её прежний размер.")
            if not size and initial % old_size:
                raise ValidationError("Количество в партии не соответствует целому числу упаковок указанной фасовки.")
            factor = new_capacity / old_size
            size_after = new_capacity
        else:
            factor = unit_factor
            size_after = size * factor or None
        initial_after = q.checked(initial * factor, "Количество партии")
        remaining_after = q.checked(remaining * factor, "Остаток партии")
        lines.extend((
            conversion_line(source, remaining, old_count, size, "До исправления"),
            conversion_line(target, remaining_after, old_count, size_after, "После исправления"),
        ))
        for key, value in (("initial", initial_after), ("remaining", remaining_after), ("capacity", size_after)):
            packaging.set_lot_quantity(lot, key, value)
        lot.product = target
        lot.save(update_fields=["product", "initial", "remaining", "capacity", "exact_quantities"])
        movement_amounts[source.pk] -= remaining
        movement_amounts[target.pk] += remaining_after
        movement_packages[source.pk] -= old_count
        movement_packages[target.pk] += Decimal(packaging.sealed(lot))
        changes[str(lot.pk)] = {"source": source.pk, "product": target.pk, "factor": str(factor),
                                "capacity": str(size_after) if size_after else ""}
    for pk, collected in {source.pk: source, target.pk: target}.items():
        if movement_amounts[pk] or movement_packages[pk]:
            record_movement(change, collected, movement_amounts[pk], movement_packages[pk], [])
    for product in {source.pk: source, target.pk: target}.values():
        current, current_packs = balances_exact().get(product.pk, (q.ZERO, Decimal(0)))
        q.checked(current, "Складской остаток")
        packaging.ensure_lots(product, current, current_packs)
    add_version(change, user, {"lines": lines, "lot_corrections": changes, "through_movement": cutoff})
    audit(user, "Исправлены партии препарата", product=target.pk, previous_product=source.pk,
          document=change.pk, lots=sorted(ids))


def lot_corrections(lot_ids):
    if not lot_ids:
        return []
    versions = VetVersion.objects.filter(
        document__kind="unit_change", payload__lot_corrections__has_any_keys=[str(pk) for pk in lot_ids],
    ).order_by("document_id").values_list("payload", flat=True)
    return [(v["through_movement"], v["lot_corrections"]) for v in versions]


def effective_allocations(document, conversions):
    """Project a movement through later unit changes and selected-batch corrections."""
    movements = list(document.movements.select_related("product"))
    lot_ids = {row["lot"] for movement in movements for row in movement.allocations}
    revisions = lot_corrections(lot_ids)
    products = {p.pk: p for p in (m.product for m in movements)}
    products.update({c.new.pk: c.new for c in conversions.values()})
    products.update(VetProduct.objects.in_bulk({change["product"] for _, batch in revisions
                                                for lot, change in batch.items() if int(lot) in lot_ids}))
    allocations = defaultdict(list)
    corrected = False
    for movement in movements:
        for entry in movement.allocations:
            pk, value, capacity = movement.product_id, q.read(entry), q.ZERO
            for through, changes in revisions:
                change = changes.get(str(entry["lot"]))
                if not change or movement.pk > through:
                    continue
                while pk != change["source"] and pk in conversions:
                    step = conversions[pk]
                    pk, value = step.new.pk, step.quantity(value)
                if pk != change["source"]:
                    raise ValidationError("Не удалось восстановить историю единиц этой партии.")
                pk, value = change["product"], q.checked(value * q.fraction(change["factor"]), "Количество партии")
                capacity = q.fraction(change["capacity"]) if change.get("capacity") else q.ZERO
                corrected = True
            for step in chain(pk, conversions):
                pk, value = step.new.pk, step.quantity(value)
                if capacity:
                    capacity = step.quantity(capacity)
            row = q.write({**entry}, "amount", value)
            if capacity:
                q.write(row, "package_size", capacity)
            allocations[pk].append(row)
    return allocations, products, corrected


def document_lines(document, version, *, history=False):
    original = version.payload["lines"]
    if history or document.kind == "unit_change" or document.state not in {"posted", "reversed"}:
        return original
    from .services import conversion_line

    conversions = load_conversions()
    allocations, products, corrected = effective_allocations(document, conversions)
    projected = project_lines(original, conversions, receipt=document.kind == "receipt")
    if not corrected:
        return projected
    lines = []
    for pk, rows in allocations.items():
        product = products[pk]
        if document.kind == "receipt":
            for row in rows:
                capacity = q.read(row, "package_size")
                packs = Decimal(row["packages"])
                if capacity:
                    packs = Decimal(q.read(row) // capacity)
                lines.append(conversion_line(product, q.read(row), packs, capacity))
        else:
            lines.append(conversion_line(product, sum((q.read(row) for row in rows), q.ZERO),
                                         sum(Decimal(row["packages"]) for row in rows)))
    represented = {m.product_id for m in document.movements.all() if m.allocations}
    lines.extend(project_lines([line for line in original if line["product"] not in represented], conversions,
                               receipt=document.kind == "receipt"))
    return lines
