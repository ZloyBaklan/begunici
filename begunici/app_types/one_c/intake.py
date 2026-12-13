import csv
import os
from functools import lru_cache
from io import StringIO
from pathlib import Path
from threading import Lock
from xml.parsers import expat

from django.conf import settings


ITEM_FIELDS = (
    ("Код 1С", "item_code"), ("Исходная единица", "begunici_unit"), ("Единица 1С", "unit_name"),
    ("Группа 1С", "item_group"), ("На исходную единицу", "units_1c_per_begunici_unit"),
    ("Концентрация", "concentration"), ("Фасовка", "package_size"),
)
ITEMS = ("02-items.csv", "begunici_name", "item_name", "item_uuid", ITEM_FIELDS)
GROUPS = {
    "feed": ("Корма", ITEMS),
    "product": ("Продукция", ITEMS),
    "vet": ("Ветпрепараты", ITEMS),
    "warehouses": ("Склады", ("01-warehouses.csv", "begunici_location", "warehouse_name", "warehouse_uuid", (
        ("Операция", "operation"), ("Код 1С", "warehouse_code"), ("Основание", "accounting_method"),
    ))),
    "production": ("Правила выпуска", ("03-production-rules.csv", "operation", "department_name", "output_item_uuid", (
        ("Счёт выпуска", "output_account"), ("Счёт затрат", "production_expense_account"),
        ("Счёт материалов", "material_account"), ("Статья", "expense_article_name"),
        ("Номенклатурная группа", "item_group_name"), ("Действует с", "effective_from"),
    ))),
    "prices": ("Плановые цены", ("04-planned-prices.csv", "price_type_name", "source_document", "item_uuid", (
        ("Код единицы", "okei_code"), ("Цена", "price"), ("Действует с", "effective_from"),
    ))),
    "partners": ("Контрагенты", ("05-partners.csv", "begunici_label", "partner_name", "partner_uuid", (
        ("ИНН", "inn"), ("КПП", "kpp"), ("Историческая накладная", "primary_document_number"),
        ("Дата накладной", "primary_document_date"),
    ))),
    "contracts": ("Договоры", ("06-contracts.csv", "operation", "contract_name", "contract_uuid", (
        ("Номер договора", "contract_number"), ("Дата договора", "contract_date"),
    ))),
    "balances": ("Исторические остатки", ("07-stock-balances.csv", "as_of", "item_name", "item_uuid", (
        ("Код 1С", "item_code"), ("Счёт", "account_code"), ("Код единицы", "okei_code"),
        ("Учётное количество", "book_quantity"), ("Учётная сумма, ₽", "book_amount"),
    ))),
}
STATUSES = {
    "confirmed": "Подтверждено для указанной операции",
    "needs_confirmation": "Требует подтверждения",
    "not_found": "Не найдено в выгрузке",
    "not_applicable": "Неприменимо",
    "history": "Исторический пример",
    "historical_confirmed": "Подтверждён исторический пример",
}
UNIT_LABELS = {"kg": "кг", "g": "г", "ml": "мл", "pcs": "шт.", "dose": "доза"}


MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_CATALOG_ROWS = 25_000
_INDEX_LOCK = Lock()


def _signature(directory, relative):
    file = directory / relative
    if not file.resolve().is_relative_to(directory) or not file.is_file():
        raise ValueError("Invalid catalogue path.")
    stat = file.stat()
    if stat.st_size > MAX_CATALOG_BYTES:
        raise ValueError("Catalogue size limit exceeded.")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _version(directory, group):
    csv_file = GROUPS[group][1][0]
    xml = "evidence/catalog-excerpt.xml"
    return (_signature(directory, csv_file),
            _signature(directory, xml) if group == "prices" and (directory / xml).exists() else None)


def _catalog_bytes(path):
    # Recheck the bound on the actual read in case the file changed after stat().
    with path.open("rb") as stream:
        raw = stream.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError("Catalogue size limit exceeded.")
    return raw


def price_item_names(directory):
    result = {}
    count = 0

    def reject_doctype(*_):
        raise ValueError("Catalogue DTDs are not supported.")

    def collect(tag, attributes):
        nonlocal count
        count += 1
        if count > MAX_CATALOG_ROWS * 4:
            raise ValueError("Too many XML elements.")
        if tag == "Номенклатура" and (uid := attributes.get("uuid")):
            name = attributes.get("имя", "")
            if len(name) > 512 or len(uid) > 100:
                raise ValueError("Invalid catalogue entry.")
            result[uid] = name

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = collect
    parser.Parse(_catalog_bytes(directory / "evidence" / "catalog-excerpt.xml"), True)
    return result


@lru_cache(maxsize=2)
def _index(directory, group, version):
    """Build only complete immutable versions. Replace input files atomically."""
    filename, source, candidate, identity, fields = GROUPS[group][1]
    names = price_item_names(directory) if version[1] else {}
    rows = []
    with StringIO(_catalog_bytes(directory / filename).decode("utf-8-sig"), newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";", strict=True)
        headers = reader.fieldnames or []
        if (not {source, candidate}.issubset(headers) or len(headers) > 100
                or len(set(headers)) != len(headers) or (filename == ITEMS[0] and "family" not in headers)):
            raise ValueError("Invalid catalogue columns.")
        for count, entry in enumerate(reader, start=1):
            if count > MAX_CATALOG_ROWS or None in entry or any(
                value is None or len(value) > 8192 for value in entry.values()
            ):
                raise ValueError("Invalid catalogue row.")
            if filename == ITEMS[0] and entry.get("family") != group:
                continue
            title = names.get(entry.get("item_uuid"), "") or entry.get(candidate, "") or ""
            searchable = " ".join((title, *entry.values())).casefold()
            status = entry.get("status", "history")
            if status == "confirmed" and group in {"production", "contracts"}:
                status = "historical_confirmed"
            if status not in STATUSES:
                continue
            values = []
            for label, key in fields:
                if not (value := entry.get(key)):
                    continue
                if key == "begunici_unit":
                    value = UNIT_LABELS.get(value, value)
                if key in {"concentration", "package_size"}:
                    unit = entry.get("concentration_unit" if key == "concentration" else "package_unit") or ""
                    value = f"{value} {UNIT_LABELS.get(unit, unit)}".strip()
                values.append((label, value))
            name = entry.get(source) or ""
            rows.append((searchable, {
                "source": name.replace("T", " ", 1) if group == "balances" else name,
                "candidate": title, "identity": entry.get(identity),
                "values": values, "status": status, "status_label": STATUSES[status],
                "evidence": entry.get("evidence"), "conversion": entry.get("conversion_evidence"),
            }))
    if version != _version(directory, group):
        raise ValueError("Catalogue changed during import.")
    return tuple(rows)


def read_catalog_review(group, query):
    group = group if group in GROUPS else "feed"
    query = query.strip()[:150]
    # Unset preserves existing installations. An explicit empty setting disables the source.
    legacy = settings.BASE_DIR / "backups" / "1c" / "catalog-intake" / "results"
    configured = getattr(settings, "ONE_C_CATALOG_INTAKE_DIR", os.environ.get("ONE_C_CATALOG_INTAKE_DIR", legacy))
    result = {
        "group": group, "groups": [(key, details[0]) for key, details in GROUPS.items()],
        "query": query, "rows": [], "available": not configured,
    }
    if not configured:
        return result
    try:
        directory = Path(configured).resolve(strict=True)
        with _INDEX_LOCK:
            index = _index(directory, group, _version(directory, group))
        term = query.casefold()
        result.update(available=True, rows=[row for text, row in index if term in text])
    except (OSError, ValueError, RuntimeError, LookupError, csv.Error, expat.ExpatError):
        # Never publish a partial import or fall back to another site's data.
        pass
    return result
