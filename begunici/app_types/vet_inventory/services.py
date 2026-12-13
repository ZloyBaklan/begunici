"""Accounting commands for medicines; treatment integration lives in bridge.py."""
import hashlib
import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from begunici.app_types.inventory.documents import read_upload
from begunici.app_types.inventory.models import write_stock_audit_log
from begunici.app_types.inventory.permissions import require_inventory
from begunici.app_types.inventory.validation import amount

from .models import VetAudit, VetDocument, VetMovement, VetOrder, VetProduct, VetSettings, VetVersion
from .permissions import require_document_editor, require_receiving
from .unit_conversion import UnitConversion, chain, load_conversions, project_lines
from . import quantities as q


def number(value):
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result

WRITEOFF_REASONS = [
    ("expired", "Истёк срок годности"), ("spoilage", "Порча / нарушение хранения"),
    ("loss", "Повреждение / утрата"), ("other", "Другая причина"),
]

CATALOG_UNITS = [("ml", "мл"), ("g", "г"), ("pcs", "шт.")]
DEFAULT_CONCENTRATION_UNITS = {"ml": "percent_wv", "l": "percent_wv", "g": "percent_ww", "kg": "percent_ww"}
PACKAGE_CONTENT_LABEL = "Фасовка"
CATALOG_CONCENTRATIONS = [choice for choice in VetProduct._meta.get_field("concentration_unit").choices
                          if choice[0].startswith("percent_")]


def catalog_name(base_name, unit, details):
    name = base_name
    if details.get("concentration"):
        value = number(details["concentration"]).replace(".", ",")
        kind = details["concentration_unit"]
        suffix = "%" if kind.startswith("percent_") else " " + dict(VetProduct._meta.get_field("concentration_unit").choices)[kind]
        name += " " + value + suffix
    if details.get("package_size"):
        name += " (" + number(details["package_size"]).replace(".", ",") + " " + dict(CATALOG_UNITS).get(
            unit, dict(VetProduct._meta.get_field("unit").choices).get(unit, "")) + ")"
    return text(name, "Полное наименование", 120)


def check_catalog_choices(unit, details, product=None):
    if unit not in dict(CATALOG_UNITS) and (product is None or product.unit != unit):
        raise ValidationError("Основная единица: выберите мл, г или шт.")
    kind = details.get("concentration_unit")
    if kind and kind not in dict(CATALOG_CONCENTRATIONS) and (
            product is None or product.concentration_unit != kind):
        raise ValidationError("Выберите один из типов процентной концентрации.")


def writeoff_reason(value):
    if value not in dict(WRITEOFF_REASONS):
        raise ValidationError("Выберите причину списания.")
    return {"reason": value, "reason_label": dict(WRITEOFF_REASONS)[value]}


def product_restrictions(product):
    # JSON snapshots intentionally stay independent of mutable catalog names.
    # Iteration also supports the existing SQLite preview; JSON containment is
    # PostgreSQL-only. Read just the line arrays, never attached binary files.
    used = product.movements.exists()
    if not used:
        for collection in (VetOrder.objects.values_list("lines", flat=True),
                           VetVersion.objects.values_list("payload__lines", flat=True)):
            if any(any(row.get("product") == product.pk for row in (lines or [])) for lines in collection.iterator()):
                used = True
                break
    return {"unit_locked": used or product.norms.exists() or product.vettreatment_set.exists() or product.clinical_doses.exists(), "size_locked": used}


def product_name_exists(name, exclude_pk=None):
    products = VetProduct.objects.active()
    if exclude_pk is not None:
        products = products.exclude(pk=exclude_pk)
    # SQLite's ILIKE/NOCASE does not fold Cyrillic; use the same comparison on
    # both preview and PostgreSQL. Callers hold the catalog/accounting lock.
    return any(existing.casefold() == name.casefold() for existing in products.values_list("name", flat=True))


def product_details(unit, values, *, allow_count_concentration=False, preserved_concentration_unit=""):
    size = values.get("package_size")
    size = amount(size, PACKAGE_CONTENT_LABEL) if str(size or "").strip() else None
    substance = text(values.get("active_substance"), "Действующее вещество", 120, False)
    concentration, concentration_unit = values.get("concentration"), values.get("concentration_unit") or ""
    if str(concentration or "").strip():
        try:
            concentration = Decimal(str(concentration).replace(",", "."))
        except InvalidOperation:
            raise ValidationError("Концентрация: введите положительное число.")
        if not concentration.is_finite() or concentration <= 0 or concentration > Decimal("999999999.999999") or concentration.as_tuple().exponent < -6:
            raise ValidationError("Концентрация: положительное число, не более 6 знаков после запятой.")
        allowed = {"ml": {"mg/ml", "g/ml", "percent_wv", "percent_vv"},
                   "l": {"mg/ml", "g/ml", "percent_wv", "percent_vv"},
                   "g": {"mg/g", "g/g", "percent_ww"}, "kg": {"mg/g", "g/g", "percent_ww"}}
        if allow_count_concentration:
            allowed["pcs"] = set().union(*allowed.values())
        if not concentration_unit and unit not in DEFAULT_CONCENTRATION_UNITS:
            raise ValidationError("Концентрация доступна для препаратов, учитываемых по объёму или массе.")
        if concentration_unit not in allowed.get(unit, set()) and not (
                preserved_concentration_unit and concentration_unit == preserved_concentration_unit):
            raise ValidationError("Единица концентрации несовместима с единицей препарата.")
        if concentration_unit.startswith("percent") and concentration > 100:
            raise ValidationError("Процент концентрации не может превышать 100.")
    else:
        concentration, concentration_unit = None, ""
    return dict(package_size=size, active_substance=substance,
                concentration=concentration, concentration_unit=concentration_unit)


@transaction.atomic
def update_product(user, pk, revision, name, category, unit, *, automatic_name=False, unit_factor=None,
                   edit_scope="future", correction_lots=(), previous_size=None, **details):
    from .catalog_edits import correct_lots

    config = lock(user, allow_receiving=True)
    product = VetProduct.objects.select_for_update().get(pk=pk)
    if product.retired_at or str(product.revision) != str(revision):
        raise ValidationError("Номенклатура уже изменена. Обновите страницу перед редактированием.")
    if category not in dict(VetProduct._meta.get_field("category").choices) or unit not in dict(VetProduct._meta.get_field("unit").choices):
        raise ValidationError("Выберите категорию и единицу измерения из списка.")
    name = text(name, "Название", 120)
    automatic_name = automatic_name or bool(product.base_name)
    restrictions = product_restrictions(product)
    if edit_scope not in {"future", "history"}:
        raise ValidationError("Выберите, как применить изменения.")
    values = {key: details.get(key, getattr(product, key)) for key in
              ("package_size", "concentration", "concentration_unit", "active_substance")}
    metadata = product_details(unit, values, allow_count_concentration=True,
                               preserved_concentration_unit=product.concentration_unit)
    if metadata and "active_substance" not in details:
        metadata["active_substance"] = product.active_substance
    fields = ("concentration", "concentration_unit", "active_substance")
    formula_changed = any(metadata.get(key, getattr(product, key)) != getattr(product, key) for key in fields)
    size_changed = metadata.get("package_size", product.package_size) != product.package_size
    if not product.base_name and name == product.name and (formula_changed or size_changed):
        name = common_product_name(product)
    if edit_scope == "history" and not any((size_changed, formula_changed, unit != product.unit)):
        raise ValidationError("Укажите, какие данные выбранных партий нужно исправить.")
    old_size = q.fraction(amount(previous_size, "Прежняя фасовка")) if str(previous_size or "").strip() else None
    if unit != product.unit and restrictions["unit_locked"] and (not formula_changed or edit_scope == "future"):
        new = _convert_product_unit(user, config, product, name, category, unit, unit_factor,
                                    {"package_size": metadata["package_size"], "new_size": size_changed and not formula_changed})
        if formula_changed:
            # Convert the old formulation first. Only new receipts use the newly selected formulation.
            if not size_changed:
                metadata["package_size"] = new.package_size
            return update_product(user, new.pk, new.revision, new.base_name, category, unit,
                                  automatic_name=True, **metadata)
        if edit_scope == "history" and size_changed:
            correct_lots(user, new, new, correction_lots, unit_factor=q.fraction(1),
                         new_capacity=q.fraction(new.package_size) if new.package_size else None,
                         previous_capacity=old_size)
        return new
    if formula_changed and restrictions["unit_locked"]:
        # A different concentration is a separate stock position. Never pool its lots or reuse its norms.
        scale = q.fraction(1)
        if unit != product.unit:
            numerator, denominator, _ = unit_ratio(product, unit, unit_factor)
            scale = q.fraction(numerator) / q.fraction(denominator)
            if not size_changed and product.package_size:
                capacity = q.fraction(product.exact_package_size or product.package_size) * scale
                metadata.update(package_size=q.displayed(capacity), exact_package_size=q.exact_value(capacity))
        elif not size_changed and product.exact_package_size:
            metadata["exact_package_size"] = product.exact_package_size
        check_catalog_choices(unit, metadata, product)
        new_name = catalog_name(name, unit, metadata)
        if product_name_exists(new_name):
            raise ValidationError("Препарат с таким названием, концентрацией и фасовкой уже есть.")
        successor = VetProduct.objects.create(name=new_name, base_name=name, unit=unit, category=category, **metadata)
        if edit_scope == "history":
            correct_lots(user, product, successor, correction_lots, unit_factor=scale,
                         new_capacity=q.fraction(metadata["package_size"]) if size_changed and metadata["package_size"] else None,
                         previous_capacity=old_size)
        product.revision += 1
        product.save(update_fields=["revision"])
        config.revision += 1
        config.save(update_fields=["revision"])
        audit(user, "Изменена концентрация карточки", product=successor.pk, previous_product=product.pk)
        return successor
    if automatic_name:
        check_catalog_choices(unit, metadata, product)
        naming = {key: metadata.get(key, getattr(product, key)) for key in
                  ("package_size", "concentration", "concentration_unit")}
        # Legacy names are not parsed or rewritten when unrelated fields are saved.
        unchanged_legacy = not product.base_name and name == product.name and unit == product.unit and all(
            naming[key] == getattr(product, key) for key in naming)
        if not unchanged_legacy:
            metadata["base_name"] = name
            name = catalog_name(name, unit, naming)
    if product_name_exists(name, exclude_pk=pk):
        raise ValidationError("Такая номенклатура уже существует.")
    before = {"name": product.name, "category": product.get_category_display(),
              "unit": product.get_unit_display()}
    before.update({key: str(getattr(product, key) or "") for key in metadata})
    if size_changed:
        metadata["exact_package_size"] = ""
    product.name, product.category, product.unit = name, category, unit
    for key, value in metadata.items():
        setattr(product, key, value)
    product.revision += 1
    product.save(update_fields=["name", "category", "unit", "revision", *metadata])
    if edit_scope == "history":
        correct_lots(user, product, product, correction_lots, unit_factor=q.fraction(1),
                     new_capacity=q.fraction(product.package_size) if size_changed and product.package_size else None,
                     previous_capacity=old_size)
    config.revision += 1
    config.save(update_fields=["revision"])
    audit(user, "Изменена номенклатура", product=product.pk, before=before,
          after={"name": product.name, "category": product.get_category_display(),
                 "unit": product.get_unit_display(),
                 **{key: str(value) if value is not None else "" for key, value in metadata.items()}})
    return product


def lock(user, *, allow_receiving=False):
    if allow_receiving:
        require_receiving(user)
    else:
        require_inventory(user)
    return VetSettings.objects.select_for_update().get(pk=1)


@transaction.atomic
def audit(user, action, **data):
    VetAudit.objects.create(created_by=user, action=action, data=data)
    write_stock_audit_log(user, "Склад ветпрепаратов", action, data)


def token(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError):
        raise ValidationError("Обновите страницу перед сохранением.")


def text(value, label, max_length, required=True):
    value = str(value or "").strip()
    if (required and not value) or len(value) > max_length:
        raise ValidationError(f"{label}: заполните поле (до {max_length} символов).")
    return value


def valid_date(value):
    try:
        result = date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError("Укажите дату документа.")
    if result > timezone.localdate():
        raise ValidationError("Приход и фактический расход нельзя оформлять будущей датой.")
    return result


def normalize_lines(rows, allow_empty=False, allow_packages_only=False, *, preserve=()):
    if not isinstance(rows, list) or len(rows) > 200:
        raise ValidationError("Допускается не более 200 позиций.")
    result, used = [], set()
    products = {p.pk: p for p in VetProduct.objects.active()}
    for row in rows:
        if not isinstance(row, dict):
            raise ValidationError("Некорректная строка номенклатуры.")
        try:
            product = products[int(row["product"])]
        except (KeyError, ValueError, TypeError):
            raise ValidationError("Номенклатура не найдена.")
        quantity = amount(row.get("amount") or 0, "Количество", allow_zero=True)
        packages = amount(row.get("packages") or 0, "Упаковки", allow_zero=True)
        raw_size = row.get("package_size", product.package_size if packages > 0 else None)
        previous = next((line for line in preserve if line["product"] == product.pk
                         and Decimal(line["amount"]) == quantity and Decimal(line["packages"]) == packages
                         and Decimal(line.get("package_size") or 0) == amount(raw_size or 0, PACKAGE_CONTENT_LABEL, allow_zero=True)
                         and (q.read(line) or packages)), None)
        if previous:
            key = (product.pk, q.read(previous, "package_size"))
            if key in used:
                raise ValidationError("Объедините повторяющиеся позиции препарата в одну строку.")
            used.add(key)
            result.append({k: v for k, v in previous.items() if k != "package"})
            continue
        size = amount(raw_size, PACKAGE_CONTENT_LABEL) if str(raw_size or "").strip() else None
        if product.base_name and (quantity or packages) and size is not None and size != product.package_size:
            raise ValidationError(f"{product.name}: для другой фасовки создайте отдельную позицию номенклатуры.")
        if product.base_name and packages and size is None:
            size = product.package_size
        precise_size = (q.fraction(product.exact_package_size) if size == product.package_size and product.exact_package_size
                        else q.fraction(size) if size else None)
        precise_quantity = q.fraction(quantity)
        if precise_size and (quantity or packages):
            if packages <= 0 or packages != packages.to_integral_value():
                raise ValidationError(f"{product.name}: укажите целое число упаковок для выбранной фасовки.")
            calculated = q.checked(precise_size * q.fraction(packages), "Общее количество")
            if quantity and quantity != q.displayed(calculated):
                raise ValidationError(f"{product.name}: количество должно равняться числу упаковок × их размеру.")
            precise_quantity = calculated
        if precise_quantity == 0 and packages == 0:
            continue
        key = (product.pk, precise_size or q.ZERO)
        if key in used:
            raise ValidationError("Объедините повторяющиеся позиции препарата в одну строку.")
        used.add(key)
        if precise_quantity == 0 and not allow_packages_only:
            raise ValidationError(f"{product.name}: укажите количество в {product.get_unit_display()}.")
        line = q.write({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                        "packages": number(packages)}, "amount", precise_quantity)
        result.append(q.write(line, "package_size", precise_size) if precise_size else line)
    if not result and not allow_empty:
        raise ValidationError("Добавьте хотя бы одну позицию с положительным количеством.")
    return result


def accounting_lines(lines):
    # The retired package label must not make an unchanged historical draft dirty.
    return [{key: value for key, value in line.items() if key != "package"} for line in lines]


def accounting_payload(payload):
    return {**payload, "lines": accounting_lines(payload["lines"])}


def balances():
    return {pk: (q.displayed(quantity), packs) for pk, (quantity, packs) in balances_exact().items()}


def balances_exact():
    return movement_totals(VetMovement.objects.all())


def movement_totals(movements):
    ordinary = Q(exact_amount="") | Q(exact_amount__isnull=True)
    rows = movements.values("product_id").annotate(
        amount=Sum("amount", filter=ordinary), packages=Sum("packages"),
    )
    amounts = {row["product_id"]: [q.fraction(row["amount"] or 0), row["packages"] or Decimal(0)]
               for row in rows}
    for pk, value in movements.exclude(ordinary).values_list("product_id", "exact_amount"):
        amounts[pk][0] += q.fraction(value)
    return {pk: tuple(value) for pk, value in amounts.items()}


def record_movement(document, product, quantity, packages, allocations):
    return VetMovement.objects.create(document=document, product=product, amount=q.displayed(quantity),
                                      exact_amount=q.exact_value(quantity), packages=packages, allocations=allocations)


def stock_rows(*, include_retired=()):
    from .packaging import grouped_stock, describe
    stock = balances_exact()
    sources = {c.new.pk: c for c in load_conversions().values()}
    lots = grouped_stock()
    rows = []
    products = VetProduct.objects.filter(Q(retired_at__isnull=True) | Q(pk__in=include_retired))
    for product in products:
        precise, packages = stock.get(product.pk, (q.ZERO, Decimal(0)))
        available = q.displayed(precise)
        sizes, unclassified = describe(lots.get(product.pk, []))
        if not lots.get(product.pk):
            unclassified = available
        label = ""
        if product.concentration:
            value = number(product.concentration).replace(".", ",")
            if product.concentration_unit.startswith("percent_"):
                existing = [Decimal(match.replace(",", ".")) for match in
                            re.findall(r"(\d+(?:[.,]\d+)?)\s*%", product.name)]
                label = "" if product.concentration in existing else value + "%"
            else:
                label = value + " " + product.get_concentration_unit_display()
                normalized = re.sub(r"\s+", "", product.name.casefold()).replace(".", ",")
                if re.search(r"(?<![\d,])" + re.escape(re.sub(r"\s+", "", label.casefold())), normalized):
                    label = ""
        measure = physical_measure(product)
        measured_exact = precise * q.fraction(measure[2])
        exact_label = ""
        if q.exact_value(precise):
            cursor = product.pk
            while cursor in sources:
                conversion = sources[cursor]
                precise *= q.fraction(conversion.denominator) / q.fraction(conversion.numerator)
                if not q.exact_value(precise):
                    exact_label = f"{number(q.displayed(precise))} {conversion.old.get_unit_display()}"
                    break
                cursor = conversion.old.pk
        rows.append({"id": product.pk, "name": product.name, "unit": product.get_unit_display(), "retired": bool(product.retired_at),
                     "group_name": common_product_name(product), "category": product.category,
                     "measure": measure, "measured_available": q.displayed(measured_exact),
                     "measured_exact": str(measured_exact), "is_approximate": bool(q.exact_value(measured_exact)),
                     "display_name": product.name + (" · " + label if label else ""),
                     "available": available, "packages": packages, "exact_label": exact_label,
                     "sizes": sizes, "unclassified": unclassified})
    return rows


def common_product_name(product):
    if product.base_name.strip():
        return product.base_name.strip()
    name = product.name.strip()
    # Strip only suffixes confirmed by structured metadata, never infer a strength.
    if product.package_size:
        match = re.search(r"\s*\((\d+(?:[.,]\d+)?)\s*(мл|г|шт\.?|л|кг)\)\s*$", name, re.I)
        if match and Decimal(match[1].replace(",", ".")) == product.package_size and match[2].casefold().rstrip(".") == product.get_unit_display().rstrip("."):
            name = name[:match.start()].strip()
    if product.concentration and product.concentration_unit.startswith("percent_"):
        match = re.search(r"\s*(\d+(?:[.,]\d+)?)\s*%\s*$", name)
        if match and Decimal(match[1].replace(",", ".")) == product.concentration:
            name = name[:match.start()].strip()
    return name or product.name


def physical_measure(product):
    unit = {"l": "ml", "kg": "g"}.get(product.unit, product.unit)
    return "product", unit, Decimal(1000) if product.unit in {"l", "kg"} else Decimal(1)


def product_groups(products=None):
    stock, groups = balances(), {}
    for product in products if products is not None else VetProduct.objects.active():
        name = common_product_name(product)
        group = groups.setdefault((name.casefold(), product.category),
            {"id": str(product.pk), "name": name, "label": name, "variants": []})
        group["variants"].append({"id": str(product.pk), "name": product.name,
            "unit": product.get_unit_display(), "available": number(stock.get(product.pk, (Decimal(0), Decimal(0)))[0])})
    return list(groups.values())


def expense_measure(product):
    from .rules import convert_dose
    if product.concentration and product.unit not in {"pcs", "dose"}:
        for unit in ("g", "ml"):
            try:
                convert_dose(product, Decimal(1), "active", unit)
                strengths = {"mg/ml": product.concentration / 1000, "g/ml": product.concentration,
                    "mg/g": product.concentration / 1000, "g/g": product.concentration,
                    "percent_wv": product.concentration / 100, "percent_ww": product.concentration / 100,
                    "percent_vv": product.concentration / 100}
                factor = strengths[product.concentration_unit] * (1000 if product.unit in {"l", "kg"} else 1)
                return "active", unit, factor
            except ValidationError:
                continue
        # A change in the stock unit does not change the original concentration basis.
    unit = {"l": "ml", "kg": "g"}.get(product.unit, product.unit)
    return "product", unit, Decimal(1000) if product.unit in {"l", "kg"} else Decimal(1)


def expense_group_key(product):
    return (common_product_name(product).casefold(), product.category, *expense_measure(product)[:2])


def expense_groups(products=None):
    from .rules import DOSE_UNITS
    stock = balances()
    groups = {}
    for product in products if products is not None else VetProduct.objects.active():
        basis, unit, factor = expense_measure(product)
        name = common_product_name(product)
        key = expense_group_key(product)
        group = groups.setdefault(key, {"id": str(product.pk), "name": name, "basis": basis,
            "unit": unit, "unit_label": dict(DOSE_UNITS)[unit], "available": Decimal(0), "variants": []})
        available = stock.get(product.pk, (Decimal(0), Decimal(0)))[0]
        group["available"] += available * factor
        group["variants"].append({"id": str(product.pk), "name": product.name,
            "available": number(available), "unit": product.get_unit_display()})
    result = list(groups.values())
    for group in result:
        label = "действующее вещество" if group["basis"] == "active" else "без концентрации"
        group["label"] = f"{group['name']} · {label}, {group['unit_label']}"
        group["available"] = number(group["available"])
    return result


def group_stock_rows(rows):
    from .rules import DOSE_UNITS
    groups = {}
    for row in rows:
        group = groups.setdefault((row["group_name"].casefold(), row["category"]),
            {"name": row["group_name"], "rows": [], "totals": {}})
        group["rows"].append(row)
        basis, unit, _factor = row["measure"]
        total = group["totals"].setdefault((basis, unit), {"basis": basis,
            "unit": dict(DOSE_UNITS)[unit], "amount": q.ZERO})
        total["amount"] += q.fraction(row["measured_exact"])
        row["measured_unit"] = dict(DOSE_UNITS)[unit]
    for group in groups.values():
        group["totals"] = list(group["totals"].values())
        for total in group["totals"]:
            total["amount"] = q.displayed(total["amount"])
    return list(groups.values())


def resolve_group_expenses(requests, *, decimal_places=9):
    from . import packaging
    from .rules import DOSE_UNITS
    if not isinstance(requests, list) or not 1 <= len(requests) <= 200:
        raise ValidationError("Добавьте от 1 до 200 строк расхода.")
    products = {str(p.pk): p for p in VetProduct.objects.active()}
    stock = balances_exact()
    lots = list(packaging.stock_lots().select_related("receipt__document"))
    by_product = defaultdict(list)
    for lot in packaging.order_lots(lots):
        by_product[str(lot.product_id)].append({"lot": lot, "remaining": packaging.lot_quantity(lot, "remaining")})
    for pk, product in products.items():
        quantity = stock.get(product.pk, (q.ZERO, Decimal(0)))[0]
        if not by_product[pk] and quantity:
            by_product[pk].append({"lot": None, "remaining": quantity})
    canonical, totals, validated = [], defaultdict(q.fraction), set()
    for request in requests:
        if not isinstance(request, dict):
            raise ValidationError("Проверьте строки расхода.")
        try:
            value = Decimal(str(request.get("amount") or 0).strip().replace(",", "."))
        except InvalidOperation:
            raise ValidationError("Количество: введите положительное число.")
        if not value.is_finite() or value < 0 or value > Decimal("999999999.999999999") or value.as_tuple().exponent < -decimal_places:
            raise ValidationError(f"Количество: неотрицательное число, не более {decimal_places} знаков после запятой.")
        if not value:
            continue
        reference = products.get(str(request.get("group")))
        if reference is None:
            raise ValidationError("Выберите общее название препарата.")
        basis, unit, _factor = expense_measure(reference)
        name = common_product_name(reference)
        candidates = [p for p in products.values() if expense_group_key(p) == expense_group_key(reference)]
        variant = str(request.get("variant") or "")
        if variant:
            candidates = [p for p in candidates if str(p.pk) == variant]
            if not candidates:
                raise ValidationError("Выбранный вариант не относится к этой группе и единице измерения.")
        chunks = []
        for product in candidates:
            if product.pk not in validated:
                if sum((part["remaining"] for part in by_product[str(product.pk)]), q.ZERO) != stock.get(product.pk, (q.ZERO, Decimal(0)))[0]:
                    raise ValidationError(f"{product.name}: остатки фасовок требуют сверки.")
                validated.add(product.pk)
            for part in by_product[str(product.pk)]:
                lot = part["lot"]
                size = packaging.lot_quantity(lot, "capacity") if lot else q.ZERO
                opened = part["remaining"] % size if size else q.ZERO
                if opened:
                    chunks.append((0, packaging.lot_order(lot), product, part, opened))
                sealed = part["remaining"] - opened
                if sealed:
                    chunks.append((1, packaging.lot_order(lot), product, part, sealed))
        needed = q.fraction(value)
        for _priority, _order, product, part, capacity in sorted(chunks, key=lambda c: (c[0], c[1])):
            if needed <= 0:
                break
            factor = q.fraction(expense_measure(product)[2])
            quantity = min(capacity, q.fraction(-((-needed * 1000 / factor) // 1)) / 1000)
            if not quantity:
                continue
            part["remaining"] -= quantity
            totals[product.pk] += quantity
            needed -= quantity * factor
        if needed > 0:
            raise ValidationError(f"{name}: недостаточно остатка в выбранных вариантах препарата.")
        canonical.append({"group": str(reference.pk), "variant": variant, "amount": number(value),
                          "basis": basis, "unit": unit, "unit_label": dict(DOSE_UNITS)[unit], "name": name})
    if not canonical:
        raise ValidationError("Добавьте хотя бы одну позицию с положительным количеством.")
    by_id = {p.pk: p for p in products.values()}
    lines = [q.write({"product": pk, "name": by_id[pk].name, "unit": by_id[pk].get_unit_display(), "packages": "0"},
                     "amount", q.checked(qty, "Расход")) for pk, qty in sorted(totals.items())]
    return lines, canonical


def order_progress(order, *, conversions=None, show_current=False):
    received_lines = [
        line
        for document in order.vetdocument_set.filter(kind="receipt", state="posted").prefetch_related("versions")
        for line in document.versions.first().payload["lines"]
    ]
    progress = _order_progress(order.lines, received_lines)
    if show_current or not progress["complete"]:
        conversions = load_conversions() if conversions is None else conversions
        lines = project_lines(order.lines, conversions)
        if lines != order.lines:
            converted = _order_progress(lines, project_lines(received_lines, conversions))
            return {**converted, "original_rows": progress["rows"]} if show_current else converted
    return progress


def _order_progress(lines, received_lines):
    received = {}
    for line in received_lines:
        key = (line["product"], q.read(line, "package_size"))
        totals = received.setdefault(key, {"amount": q.ZERO, "packages": Decimal(0)})
        totals["amount"] += q.read(line)
        totals["packages"] += Decimal(line["packages"])
    rows, any_received, complete = [], False, True
    for line in lines:
        if size := q.read(line, "package_size"):
            totals = received.get((line["product"], size), {})
        else:
            totals = {field: sum((value[field] for (pk, _), value in received.items() if pk == line["product"]),
                                 q.ZERO if field == "amount" else Decimal(0))
                      for field in ("amount", "packages")}
        delivered = totals.get("amount", q.ZERO)
        packs = totals.get("packages", Decimal(0))
        missing = max(q.read(line) - delivered, q.ZERO)
        missing_packs = max(Decimal(line["packages"]) - packs, Decimal(0))
        covered = missing == 0 and missing_packs == 0
        complete = complete and covered
        any_received = any_received or delivered > 0 or packs > 0
        rows.append({**line, "received": q.displayed(delivered), "received_packages": packs,
                     "missing": q.displayed(missing), "missing_exact": q.exact_value(missing),
                     "missing_packages": missing_packs, "covered": covered})
    return {"rows": rows, "complete": complete, "partial": any_received and not complete,
            "label": "Выполнена" if complete else "Частично выполнена" if any_received else "Ожидает прихода"}


def order_product_ids(order):
    conversions = load_conversions()
    products = set()
    for row in order.lines:
        product_id = row["product"]
        for conversion in chain(product_id, conversions):
            product_id = conversion.new.pk
        products.add(product_id)
    return products


def receipt_suggestions(order):
    result = []
    for row in order_progress(order)["rows"]:
        proposed = {**row, "amount": number(row["missing"]), "packages": number(row["missing_packages"])}
        proposed.pop("amount_exact", None)
        if row["missing_exact"]:
            proposed["amount_exact"] = row["missing_exact"]
        result.append({k: v for k, v in proposed.items() if k in
                       {"product", "name", "unit", "amount", "packages", "package_size", "amount_exact", "package_size_exact"}})
    return result


@transaction.atomic
def create_product(user, name, category, unit, *, automatic_name=False, **details):
    lock(user, allow_receiving=True)
    if category not in dict(VetProduct._meta.get_field("category").choices) or unit not in dict(VetProduct._meta.get_field("unit").choices):
        raise ValidationError("Выберите категорию и единицу измерения из списка.")
    name = text(name, "Название", 120)
    metadata = product_details(unit, details)
    if automatic_name:
        check_catalog_choices(unit, metadata)
        metadata["base_name"] = name
        name = catalog_name(name, unit, metadata)
    if product_name_exists(name):
        raise ValidationError("Такая номенклатура уже существует.")
    product = VetProduct.objects.create(name=name, category=category, unit=unit,
                                       **metadata)
    config = VetSettings.objects.get(pk=1)
    config.revision += 1
    config.save(update_fields=["revision"])
    audit(user, "Добавлена номенклатура", product=product.pk, name=product.name, unit=unit)
    return product


@transaction.atomic
def create_order(user, supplier, note, lines, request_token):
    lock(user, allow_receiving=True)
    request_token = token(request_token)
    existing = VetOrder.objects.filter(token=request_token).first()
    if existing:
        return existing
    order = VetOrder.objects.create(created_by=user, supplier=text(supplier, "Поставщик", 200),
                                     note=text(note, "Примечание", 4000, False),
                                     lines=normalize_lines(lines), token=request_token)
    audit(user, "Создана заявка на приход", order=order.pk)
    return order


def add_version(document, user, payload, upload=None, previous=None):
    data = {"filename": "", "content": b"", "content_type": "", "sha256": ""}
    if previous:
        data = {key: getattr(previous, key) for key in data}
    if upload:
        content, filename, content_type = read_upload(upload)
        data = {"filename": filename, "content": content, "content_type": content_type,
                "sha256": hashlib.sha256(content).hexdigest()}
    return VetVersion.objects.create(document=document, number=document.revision,
                                      created_by=user, payload=payload, **data)


def convert_drafts(user, conversion):
    versions = VetVersion.objects.filter(
        document__state="draft", number=F("document__revision"),
    ).select_related("document").defer("content")
    for version in versions.iterator():
        payload = version.payload
        lines = payload.get("lines", [])
        selections = payload.get("group_expenses", [])
        old_id = str(conversion.old.pk)
        if not (any(line["product"] == conversion.old.pk for line in lines)
                or any(old_id in (str(row.get("group")), str(row.get("variant"))) for row in selections)):
            continue
        document = version.document
        payload = {**payload, "lines": project_lines(
            lines, {conversion.old.pk: conversion}, receipt=document.kind == "receipt",
        )}
        # Preserve the resolved positions; a retired choice must not allocate from a different group.
        payload.pop("group_expenses", None)
        document.revision += 1
        document.save(update_fields=["revision"])
        add_version(document, user, payload, previous=version)


def conversion_line(product, quantity, packages, capacity=None, direction=""):
    line = q.write({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                    "packages": number(packages), "direction": direction}, "amount", quantity)
    return q.write(line, "package_size", capacity) if capacity else line


def unit_ratio(product, unit, unit_factor):
    old_measure, new_measure = physical_measure(product), physical_measure(VetProduct(unit=unit))
    to_pieces = unit == "pcs" and old_measure[1] in {"g", "ml"}
    content_unit = dict(CATALOG_UNITS)[old_measure[1]] if to_pieces else ""
    ratio = amount(unit_factor, f"Сколько {content_unit} в 1 шт." if to_pieces else "Количество в новой единице")
    if old_measure[1] == new_measure[1] and ratio != old_measure[2] / new_measure[2]:
        raise ValidationError("Для этих единиц используйте точный коэффициент пересчёта.")

    numerator, denominator = (old_measure[2], ratio) if to_pieces else (ratio, Decimal(1))
    return numerator, denominator, to_pieces


def _convert_product_unit(user, config, product, name, category, unit, unit_factor, details):
    from . import packaging, rules, treatments

    numerator, denominator, to_pieces = unit_ratio(product, unit, unit_factor)
    ratio = denominator if to_pieces else numerator
    content_unit = dict(CATALOG_UNITS)[physical_measure(product)[1]] if to_pieces else ""

    def scale(value):
        return q.checked(q.fraction(value) * q.fraction(numerator) / q.fraction(denominator),
                         "Количества после пересчёта")

    # An old piece represents one full package when the new unit measures its contents.
    piece_to_content = product.unit == "pcs" and unit in {"g", "ml", "kg", "l"}
    if details.get("new_size"):
        capacity = q.fraction(details["package_size"]) if details["package_size"] else None
    else:
        capacity = (scale(product.exact_package_size or product.package_size) if product.package_size
                    else q.fraction(ratio) if piece_to_content else None)
    metadata = product_details(unit, {
        "package_size": number(q.displayed(capacity)) if capacity and q.displayed(capacity) else None,
        "active_substance": product.active_substance,
        "concentration": product.concentration,
        "concentration_unit": product.concentration_unit,
    }, allow_count_concentration=True, preserved_concentration_unit=product.concentration_unit)
    if capacity:
        metadata["exact_package_size"] = q.exact_value(capacity)
    if piece_to_content and not product.base_name and name == product.name:
        units = re.escape(VetProduct(unit=unit).get_unit_display())
        suffix = re.search(rf"\s+\(?(\d+(?:[.,]\d+)?)\s*{units}\)?$", name, re.I)
        if suffix and Decimal(suffix[1].replace(",", ".")) == capacity:
            name = name[:suffix.start()]
    new_name = catalog_name(name, unit, metadata)
    if product_name_exists(new_name, exclude_pk=product.pk):
        raise ValidationError("Препарат в новой фасовке уже есть. Автоматически объединять остатки нельзя.")

    old_quantity, old_packages = balances_exact().get(product.pk, (q.ZERO, Decimal(0)))
    new_quantity = scale(old_quantity)
    lots = packaging.ensure_lots(product, old_quantity, old_packages)
    if any(lot.packages and not packaging.lot_quantity(lot, "capacity")
           and not packaging.lot_quantity(lot, "remaining") for lot in lots):
        raise ValidationError("У старого остатка есть упаковки без учтённого количества. Сначала сверьте их содержимое.")
    document = VetDocument.objects.create(kind="unit_change", state="posted", created_by=user,
                                          posted_by=user, posted_at=timezone.now())
    old_line = conversion_line(product, old_quantity, old_packages, direction="До пересчёта")
    product.retired_at = timezone.now()
    product.revision += 1
    product.save(update_fields=["retired_at", "revision"])
    new_product = VetProduct.objects.create(name=new_name, base_name=name, category=category, unit=unit, **metadata)
    conversion = UnitConversion(product, new_product, numerator, denominator)
    new_lines = move_converted_lots(document, conversion, lots, old_quantity, old_packages, new_quantity)
    if to_pieces:
        note = f"1 шт. = {number(ratio)} {content_unit}."
    else:
        note = f"1 {product.get_unit_display()} = {number(ratio)} {new_product.get_unit_display()}."
    add_version(document, user, {
        "lines": [old_line, *new_lines], "note": note, "previous_product": product.pk,
        "product": new_product.pk, "conversion": {"numerator": number(numerator), "denominator": number(denominator)},
    })
    rules.convert_product_rules(conversion)
    treatments.convert_pending(conversion)
    convert_drafts(user, conversion)
    check_open_quantities(conversion)
    config.revision += 1
    config.save(update_fields=["revision"])
    audit(user, "Изменена единица измерения", product=new_product.pk, previous_product=product.pk,
          document=document.pk, conversion=note, before=old_line,
          after=q.write({"unit": new_product.get_unit_display()}, "amount", new_quantity))
    return new_product


def move_converted_lots(document, conversion, lots, old_quantity, old_packages, new_quantity):
    from .packaging import lot_quantity, sealed, set_lot_quantity

    old_allocations, new_allocations, new_lines = [], [], []
    for lot in lots:
        remaining, initial, lot_capacity = (lot_quantity(lot, key) for key in ("remaining", "initial", "capacity"))
        old_allocations.append(q.write({"lot": lot.pk, "packages": number(sealed(lot))}, "amount", remaining))
        # Keep the lot ID and receipt so a later storno can restore the original allocation.
        remaining = conversion.quantity(remaining)
        lot_capacity = (conversion.quantity(lot_capacity) if lot_capacity else
                        conversion.quantity(1)
                        if conversion.piece_to_content and not lot.packages else None)
        for key, value in (("initial", conversion.quantity(initial)), ("remaining", remaining), ("capacity", lot_capacity)):
            set_lot_quantity(lot, key, value)
        lot.product = conversion.new
        lot.save(update_fields=["initial", "remaining", "capacity", "product", "exact_quantities"])
        packs = sealed(lot)
        new_allocations.append(q.write({"lot": lot.pk, "packages": number(packs)}, "amount", remaining))
        if remaining or packs:
            new_lines.append(conversion_line(conversion.new, remaining, packs, lot_capacity, "После пересчёта"))
    if old_quantity or old_packages:
        record_movement(document, conversion.old, -old_quantity, -old_packages, old_allocations)
        record_movement(document, conversion.new, new_quantity,
                        sum(Decimal(a["packages"]) for a in new_allocations), new_allocations)
    return new_lines or [conversion_line(conversion.new, q.ZERO, Decimal(0), direction="После пересчёта")]


def check_open_quantities(conversion):
    from begunici.app_types.clinical.models import Dose, Episode
    from begunici.app_types.clinical.services import totals

    conversions = load_conversions()
    ancestors = {pk for pk in conversions if any(step.old.pk == conversion.old.pk
                                                 for step in chain(pk, conversions))}
    for order in VetOrder.objects.only("id", "lines").iterator():
        if any(line["product"] in ancestors for line in order.lines):
            order_progress(order, conversions=conversions)
    episodes = Dose.objects.filter(product_id__in=ancestors).values_list("event__episode_id", flat=True)
    for episode in Episode.objects.filter(pk__in=episodes, closed_on__isnull=True):
        totals(episode, conversions=conversions)


@transaction.atomic
def create_document(user, kind, document_date, number_, lines, note, request_token, order_id=None, upload=None, reason=None, group_expenses=None):
    lock(user, allow_receiving=kind == "receipt")
    if kind not in {"receipt", "consume", "writeoff"}:
        raise ValidationError("Неизвестный вид документа.")
    request_token = token(request_token)
    existing = VetDocument.objects.filter(token=request_token).first()
    if existing:
        require_document_editor(user, existing.kind)
        return existing
    order = None
    if kind == "receipt":
        order = VetOrder.objects.filter(pk=order_id).first()
        if not order:
            raise ValidationError("Приходная накладная создаётся из входящей заявки.")
    if group_expenses is not None:
        if kind not in {"consume", "writeoff"}:
            raise ValidationError("Групповой выбор доступен только для расхода и списания.")
        clean_lines, group_expenses = resolve_group_expenses(group_expenses)
    else:
        clean_lines = normalize_lines(lines, allow_packages_only=kind in {"consume", "writeoff"},
                                      preserve=receipt_suggestions(order) if order else ())
    if order and not {line["product"] for line in clean_lines} <= order_product_ids(order):
        raise ValidationError("В накладной есть препарат, не указанный в заявке. Создайте для него заявку.")
    document = VetDocument.objects.create(kind=kind, date=valid_date(document_date), order=order,
        number=text(number_, "Номер накладной", 100, kind == "receipt"), token=request_token, created_by=user)
    payload = {"lines": clean_lines, "note": text(note, "Примечание", 4000, False)}
    if group_expenses is not None:
        payload["group_expenses"] = group_expenses
    if kind == "writeoff":
        document.number = document.act_number
        document.save(update_fields=["number"])
        payload.update(writeoff_reason(reason))
        payload["note"] = text(note, "Обоснование списания", 4000)
    if kind == "consume":
        payload["note"] = text(note, "Основание прочего расхода", 4000)
    add_version(document, user, payload, upload)
    audit(user, "Создан черновик", document=document.pk)
    return document


def checked_document(user, pk, revision):
    lock(user, allow_receiving=True)
    document = VetDocument.objects.select_for_update().get(pk=pk)
    require_document_editor(user, document.kind)
    if hasattr(document, "clinical_episode"):
        raise ValidationError("Итоговый расход лечения подтверждается в истории болезни.")
    if str(document.revision) != str(revision):
        raise ValidationError("Документ изменился. Обновите страницу и проверьте новую версию.")
    return document


@transaction.atomic
def edit_draft(user, pk, revision, lines, note, upload=None, replace_confirmed=False, reason=None, group_expenses=None):
    document = checked_document(user, pk, revision)
    if document.state != "draft":
        raise ValidationError("Изменять можно только черновик. Для подтверждённого документа используйте сторно.")
    previous = document.versions.first()
    if upload and previous.filename and not replace_confirmed:
        raise ValidationError("Подтвердите замену вложения. Предыдущая версия останется в истории.")
    if group_expenses is not None:
        if document.kind not in {"consume", "writeoff"}:
            raise ValidationError("Групповой выбор доступен только для расхода и списания.")
        clean_lines, group_expenses = resolve_group_expenses(group_expenses)
    else:
        clean_lines = normalize_lines(lines, allow_packages_only=document.kind in {"consume", "writeoff"},
                                      preserve=previous.payload["lines"])
    if document.order_id and not {line["product"] for line in clean_lines} <= order_product_ids(document.order):
        raise ValidationError("Позиция отсутствует в заявке.")
    payload = {**previous.payload, "lines": clean_lines, "note": text(note, "Примечание", 4000, False)}
    payload.pop("group_expenses", None)
    if group_expenses is not None:
        payload["group_expenses"] = group_expenses
    if document.kind == "consume":
        payload["note"] = text(note, "Основание прочего расхода", 4000)
    if document.kind == "writeoff":
        payload.update(writeoff_reason(reason if reason is not None else previous.payload.get("reason")))
        payload["note"] = text(note, "Обоснование списания", 4000)
        if previous.filename and not upload and accounting_payload(payload) != accounting_payload(previous.payload):
            raise ValidationError("Состав или причина списания изменились. Приложите исправленный акт; старый останется в истории.")
    document.revision += 1
    document.save(update_fields=["revision"])
    add_version(document, user, payload, upload, previous)
    audit(user, "Исправлен черновик", document=document.pk, revision=document.revision)
    return document


@transaction.atomic
def confirm_document(user, pk, revision):
    document = checked_document(user, pk, revision)
    if document.state == "posted":
        return document  # A repeated confirmation never doubles the ledger.
    if document.state != "draft":
        raise ValidationError("Этот документ уже отменён или сторнирован.")
    version = document.versions.first()
    if "group_expenses" in version.payload:
        lines, requests = resolve_group_expenses(version.payload["group_expenses"])
        if lines != accounting_lines(version.payload["lines"]) or requests != version.payload["group_expenses"]:
            raise ValidationError("Остатки или варианты препарата изменились. Обновите состав черновика и проверьте расшифровку перед подтверждением.")
    if document.kind == "writeoff":
        writeoff_reason(version.payload.get("reason"))
        text(version.payload.get("note"), "Обоснование списания", 4000)
        if not version.filename or not version.content:
            raise ValidationError("Для списания прикрепите подтверждающий акт (PDF или XLSX).")
    sign = 1 if document.kind == "receipt" else -1
    apply_movements(document, version.payload["lines"], sign)
    document.state, document.posted_at, document.posted_by = "posted", timezone.now(), user
    document.save(update_fields=["state", "posted_at", "posted_by"])
    action = {"receipt": "Подтверждён приход", "consume": "Подтверждён расход", "writeoff": "Подтверждено списание по акту"}[document.kind]
    audit(user, action, document=document.pk, revision=document.revision)
    return document


def reversal_lines(document):
    from .catalog_edits import document_lines

    return accounting_lines(document_lines(document, document.versions.first()))


@transaction.atomic
def apply_movements(document, lines, sign):
    from . import packaging
    from .catalog_edits import effective_allocations
    VetSettings.objects.select_for_update().get(pk=1)
    current = balances_exact()
    source_allocations, uncertain_receipts = {}, set()
    if document.reversal_of_id:
        conversions = load_conversions()
        source_allocations, _, _ = effective_allocations(document.reversal_of, conversions)
        for original in document.reversal_of.movements.all():
            if not original.allocations:
                steps = list(chain(original.product_id, conversions))
                if steps:
                    uncertain_receipts.add(steps[-1].new.pk)
    grouped = defaultdict(list)
    for line in lines:
        grouped[line["product"]].append(line)
    for pk, rows in grouped.items():
        product = VetProduct.objects.get(pk=pk)
        if product.retired_at:
            raise ValidationError(f"{product.name}: единица учёта изменена. Используйте действующую карточку препарата.")
        if any(line["unit"] != product.get_unit_display() for line in rows):
            raise ValidationError(f"{product.name}: единица документа отличается от текущей. Требуется сверка.")
        quantity = sum((q.read(line) for line in rows), q.ZERO) * sign
        packages = sum((Decimal(line["packages"]) for line in rows), Decimal(0)) * sign
        old_quantity, old_packages = current.get(pk, (q.ZERO, Decimal(0)))
        original_entries = source_allocations.get(pk)
        if old_quantity + quantity < 0 or (not original_entries and old_packages + packages < 0):
            raise ValidationError(f"{product.name}: недостаточно остатков. Доступно {number(q.displayed(old_quantity))} {product.get_unit_display()}, упаковок {number(old_packages)}.")
        lots = packaging.ensure_lots(product, old_quantity, old_packages)
        if original_entries:
            if sum(q.read(entry) for entry in original_entries) != abs(quantity):
                raise ValidationError(f"{product.name}: исходные количества не совпадают с движением. Сторно не выполнено.")
            allocations = packaging.reverse_allocations(original_entries, product, sign)
            packages = sum((Decimal(a["packages"]) for a in allocations), Decimal(0)) * sign
        elif pk in uncertain_receipts and sign < 0:
            raise ValidationError(f"{product.name}: у старого прихода не сохранены данные партии для сторно.")
        elif sign > 0:
            allocations = packaging.receive(product, rows)
        else:
            allocations = packaging.consume(lots, rows)
            packages = -sum((Decimal(a["packages"]) for a in allocations), Decimal(0))
        movement = record_movement(document, product, quantity, packages, allocations)
        if sign > 0 and not original_entries:
            from .models import VetStockLot
            VetStockLot.objects.filter(pk__in=[a["lot"] for a in allocations]).update(receipt=movement)


@transaction.atomic
def cancel_draft(user, pk, revision):
    document = checked_document(user, pk, revision)
    if document.state != "draft":
        raise ValidationError("Отменить можно только черновик.")
    document.state = "cancelled"
    document.save(update_fields=["state"])
    audit(user, "Отменён черновик", document=document.pk)


@transaction.atomic
def reverse_document(user, pk, reason):
    lock(user)
    document = VetDocument.objects.select_for_update().get(pk=pk)
    if hasattr(document, "clinical_episode"):
        raise ValidationError("Расход завершённого лечения сохраняется в истории болезни.")
    reason = text(reason, "Причина сторно", 2000)
    if document.state != "posted" or document.kind in {"reversal", "treatment", "unit_change"}:
        raise ValidationError("Сторно доступно для подтверждённого прихода или расхода.")
    reversal = VetDocument.objects.create(kind="reversal", order=document.order, reversal_of=document,
                                           created_by=user, posted_by=user, posted_at=timezone.now(), state="posted")
    lines = reversal_lines(document)
    add_version(reversal, user, {"lines": lines, "note": reason})
    apply_movements(reversal, lines, -1 if document.kind == "receipt" else 1)
    document.state = "reversed"
    document.save(update_fields=["state"])
    audit(user, "Сторно", document=document.pk, reversal=reversal.pk, reason=reason)
    return reversal
