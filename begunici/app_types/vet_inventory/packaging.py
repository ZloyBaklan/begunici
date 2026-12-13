"""Physical package allocation; all writes share the medicine ledger lock."""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Q

from .models import VetStockLot
from . import quantities as q

ZERO = Decimal(0)


def lot_quantity(lot, key):
    return q.fraction((lot.exact_quantities or {}).get(key) or getattr(lot, key) or 0)


def set_lot_quantity(lot, key, value):
    cache = None if value is None else q.displayed(value)
    setattr(lot, key, None if key == "capacity" and not cache else cache)
    exact = q.exact_value(value) if value is not None else ""
    if lot.exact_quantities is None:
        lot.exact_quantities = {}
    if exact:
        lot.exact_quantities[key] = exact
    else:
        lot.exact_quantities.pop(key, None)


def stock_lots():
    return VetStockLot.objects.filter(Q(remaining__gt=0) | Q(exact_quantities__has_key="remaining"))


def sealed(lot):
    capacity = lot_quantity(lot, "capacity")
    return lot_quantity(lot, "remaining") // capacity if capacity else lot.packages


def lot_order(lot):
    return (lot.receipt.document.date if lot and lot.receipt_id else date.min, lot.pk if lot else 0)


def order_lots(lots):
    return sorted(lots, key=lot_order)


def ensure_lots(product, quantity, packages):
    lots = order_lots(VetStockLot.objects.select_for_update().filter(product=product).prefetch_related("receipt__document"))
    if not lots and (quantity or packages):
        # Legacy stock remains unclassified: its package size is not guessed.
        lot = VetStockLot(product=product, packages=packages)
        for key in ("initial", "remaining"):
            set_lot_quantity(lot, key, quantity)
        lot.save()
        lots = [lot]
    if sum((lot_quantity(lot, "remaining") for lot in lots), q.ZERO) != quantity or sum((sealed(lot) for lot in lots), ZERO) != packages:
        raise ValidationError(f"{product.name}: остатки фасовок не совпадают с учётом. Требуется сверка.")
    return lots


def grouped_stock():
    result = defaultdict(list)
    for lot in stock_lots().select_related("product"):
        result[lot.product_id].append(lot)
    return result


def describe(lots):
    groups = {}
    unclassified = q.ZERO
    for lot in lots:
        capacity = lot_quantity(lot, "capacity")
        remaining = lot_quantity(lot, "remaining")
        if not capacity:
            unclassified += remaining
            continue
        row = groups.setdefault(capacity, {"capacity": q.displayed(capacity), "sealed": ZERO, "opened": q.ZERO})
        row["sealed"] += sealed(lot)
        row["opened"] += remaining % capacity
    for row in groups.values():
        row["opened"] = q.displayed(row["opened"])
    return list(groups.values()), q.displayed(unclassified)


def receive(product, lines):
    allocations = []
    for line in lines:
        capacity = q.read(line, "package_size") or None
        qty, packs = q.read(line), Decimal(line["packages"])
        lot = VetStockLot(product=product, packages=packs)
        for key, value in (("initial", qty), ("remaining", qty), ("capacity", capacity)):
            set_lot_quantity(lot, key, value)
        lot.save()
        allocations.append(q.write({"lot": lot.pk, "packages": str(packs)}, "amount", qty))
    return allocations


def consume(lots, lines):
    allocations = []

    def take(lot, qty, packs=ZERO):
        before = sealed(lot)
        set_lot_quantity(lot, "remaining", lot_quantity(lot, "remaining") - qty)
        if not lot_quantity(lot, "capacity"):
            lot.packages -= packs
        consumed_packs = before - sealed(lot)
        lot.save(update_fields=["remaining", "packages", "exact_quantities"])
        allocations.append(q.write({"lot": lot.pk, "packages": str(consumed_packs)}, "amount", qty))

    for line in lines:
        needed, requested_packs = q.read(line), Decimal(line["packages"])
        capacity = q.read(line, "package_size")
        if capacity and requested_packs:
            for lot in lots:
                if lot_quantity(lot, "capacity") == capacity and needed:
                    qty = min(needed, sealed(lot) * capacity)
                    if qty:
                        take(lot, qty)
                        needed -= qty
            if needed:
                raise ValidationError(f"{line['name']}: недостаточно закрытых упаковок выбранной фасовки.")
            continue
        # Every opened container is used before opening a sealed one.
        for lot in lots:
            lot_capacity = lot_quantity(lot, "capacity")
            if needed and lot_capacity and (opened := lot_quantity(lot, "remaining") % lot_capacity):
                qty = min(needed, opened)
                take(lot, qty)
                needed -= qty
        for lot in lots:
            if needed and (remaining := lot_quantity(lot, "remaining")):
                qty = min(needed, remaining)
                take(lot, qty)
                needed -= qty
        if needed:
            raise ValidationError(f"{line['name']}: недостаточно содержимого упаковок.")
        if requested_packs:
            # Old documents accounted packages independently of their content.
            for lot in lots:
                if requested_packs and not lot_quantity(lot, "capacity"):
                    packs = min(requested_packs, lot.packages)
                    take(lot, q.ZERO, packs)
                    requested_packs -= packs
            if requested_packs:
                raise ValidationError(f"{line['name']}: для списания целых упаковок укажите их размер.")
    return allocations


def reverse_allocations(original_allocations, product, sign):
    allocations = []
    for entry in reversed(original_allocations):
        lot = VetStockLot.objects.select_for_update().filter(pk=entry["lot"], product=product).first()
        if lot is None:
            raise ValidationError(f"{product.name}: исходная партия не найдена. Сторно не выполнено.")
        qty, packs = q.read(entry), Decimal(entry["packages"])
        remaining, initial, capacity = (lot_quantity(lot, key) for key in ("remaining", "initial", "capacity"))
        before = sealed(lot)
        if sign < 0:
            if remaining != initial or (not capacity and lot.packages != packs):
                raise ValidationError(f"{product.name}: приход уже использован. Сначала сторнируйте связанный расход.")
            set_lot_quantity(lot, "remaining", q.ZERO)
            lot.packages = ZERO
        else:
            if remaining + qty > initial:
                raise ValidationError(f"{product.name}: сторно превышает исходное количество партии.")
            set_lot_quantity(lot, "remaining", remaining + qty)
            if not capacity:
                lot.packages += packs
        lot.save(update_fields=["remaining", "packages", "exact_quantities"])
        changed = (sealed(lot) - before) * sign
        allocations.append(q.write({"lot": lot.pk, "packages": str(changed)}, "amount", qty))
    return allocations
