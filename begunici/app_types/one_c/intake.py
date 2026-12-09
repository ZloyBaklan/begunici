import csv
from pathlib import Path
from xml.etree import ElementTree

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


def read_catalog_review(group, query):
    group = group if group in GROUPS else "feed"
    filename, source, candidate, identity, fields = GROUPS[group][1]
    directory = Path(getattr(settings, "ONE_C_CATALOG_INTAKE_DIR",
                             settings.BASE_DIR / "backups" / "1c" / "catalog-intake" / "results"))
    query = query.strip()[:150]
    rows = []
    available = True
    names = price_item_names(directory) if group == "prices" else {}
    try:
        with (directory / filename).open(encoding="utf-8-sig", newline="") as stream:
            for entry in csv.DictReader(stream, delimiter=";"):
                if filename == ITEMS[0] and entry.get("family") != group:
                    continue
                title = names.get(entry.get("item_uuid"), "") or entry.get(candidate, "") or ""
                searchable = " ".join([title, *(value for value in entry.values() if isinstance(value, str))])
                if query.casefold() not in searchable.casefold():
                    continue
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
                rows.append({
                    "source": name.replace("T", " ", 1) if group == "balances" else name,
                    "candidate": title, "identity": entry.get(identity),
                    "values": values, "status": status, "status_label": STATUSES[status],
                    "evidence": entry.get("evidence"), "conversion": entry.get("conversion_evidence"),
                })
    except (OSError, UnicodeError, csv.Error):
        rows.clear()
        available = False
    return {
        "group": group, "groups": [(key, details[0]) for key, details in GROUPS.items()],
        "query": query, "rows": rows, "available": available,
    }


def price_item_names(directory):
    try:
        tree = ElementTree.parse(directory / "evidence" / "catalog-excerpt.xml")
    except (OSError, ElementTree.ParseError):
        return {}
    return {
        card.get("uuid"): card.get("имя", "") for card in tree.findall("Номенклатура") if card.get("uuid")
    }
