from collections import Counter

from .forms import COMMERCIAL


ITEM = ("Номенклатура", "item", "@item")
QUANTITY = ("Количество", "quantity", "quantity", "@unit")
ACCOUNTS = ("Счёт учёта", "accounts", "account")
SALE_ACCOUNTS = ("Счета учёта", "accounts", "account", "income_account", "cost_account", "vat_account")
PRICE = ("Цена", "number", "price")
AMOUNT = ("Сумма", "number", "line_sum")
TAX = (
    PRICE, AMOUNT, ("% НДС", "rate", "vat"), ("НДС", "number", "vat_sum"), ("Всего", "number", "#gross"),
)
TABLES = {
    "sale": (ITEM, QUANTITY, *TAX, SALE_ACCOUNTS),
    "supplier": (ITEM, QUANTITY, *TAX, ACCOUNTS),
    "service": (("Услуга", "item", "@item", "content"), QUANTITY, *TAX, SALE_ACCOUNTS),
    "customer": (ITEM, QUANTITY, *TAX),
    "retail-receipt": (ITEM, QUANTITY, *TAX),
    "retail-report": (ITEM, QUANTITY, *TAX, SALE_ACCOUNTS),
    "counts": (
        ITEM, ("Кол-во факт", "number", "quantity"), ("Кол-во учёт", "quantity", "book_quantity", "@unit"),
        ("Отклонение", "number", "#difference"), PRICE, ("Сумма факт", "number", "line_sum"),
        ("Сумма учёт", "number", "book_sum"), ACCOUNTS,
    ),
    "surplus": (ITEM, QUANTITY, PRICE, AMOUNT, ACCOUNTS),
    "writeoff": (ITEM, QUANTITY, ACCOUNTS),
    "prices": (ITEM, PRICE),
    "assembly": (ITEM, QUANTITY, ACCOUNTS),
    "transfer": (ITEM, QUANTITY, ACCOUNTS),
    "consume": (
        ITEM, QUANTITY, ACCOUNTS, ("Счёт затрат и аналитика", "analysis", "#consume_account", "@group"),
    ),
    "staff": (
        ITEM, QUANTITY, ("Физическое лицо", "analysis", "@employee"),
        ("Назначение и аналитика", "analysis", "purpose", "@expense"),
        ("Счета учёта и передачи", "accounts", "account", "handover_account"),
    ),
    "production": (
        ("Продукция", "item", "@item"), QUANTITY, ("Цена плановая", "number", "price"),
        ("Сумма плановая", "number", "line_sum"), ACCOUNTS,
        ("Номенклатурная группа", "analysis", "@group"),
    ),
    "production-material": (
        ITEM, QUANTITY, ACCOUNTS, ("Статья затрат", "analysis", "@expense"),
        ("Номенклатурная группа", "analysis", "@group"), ("Продукция", "analysis", "@output_item"),
    ),
}

DOC = ("number", "date", "time")
HEADERS = {
    "sale": [(DOC, ("@org",)), (("@partner",), ("@warehouse",)), (("@contract", "partner_type"), ()),
             (("sale_format",), ("includes_vat", "tax_mode"))],
    "supplier": [
        (("incoming_number", "incoming_date"), ("@org",)), (DOC, ()),
        (("@partner",), ("@warehouse",)), (("@contract", "partner_type"), ("@department",)),
        (("incoming_upd",), ("includes_vat", "tax_mode")),
    ],
    "service": [(DOC, ("@org",)), (("@partner",), ("includes_vat", "tax_mode")), (("@contract", "partner_type"), ())],
    "customer": [
        (DOC, ("@org",)), (("@partner",), ("@bank_account",)), (("@contract", "partner_type"), ("includes_vat", "delivery")),
    ],
    "consume": [(DOC, ("@org",)), (("@department",), ("@warehouse",)), (("@expense",), ("expense_account",))],
    "staff": [(DOC, ("@org",)), (("@department",), ("@warehouse", "expense_account"))],
    "transfer": [(DOC, ("@org",)), (("@warehouse",), ("@destination",)), (("tax_mode",), ())],
    "assembly": [(DOC, ("@org",)), (("@result",), ("@warehouse",)),
                 (("result_quantity", "@result_unit", "result_account"), ("result_stock_type",))],
    "prices": [(DOC, ()), (("@price_type",), ())],
    "counts": [(DOC, ("@org",)), (("@warehouse",), ("@employee",)),
               (("from_date", "to_date"), ("reason",))],
    "surplus": [(DOC, ("@org",)), (("basis",), ("@warehouse", "@income"))],
    "writeoff": [(DOC, ("@org",)), (("basis",), ("@warehouse",))],
    "production": [(DOC, ("@org",)), (("expense_account", "@department"), ("@warehouse",))],
    "retail-report": [(DOC, ("@org",)), (("@cash_register", "shift"), ("@warehouse", "@department")),
                      (("@price_type", "tax_mode"), ("cash_paid",))],
    "retail-receipt": [(DOC, ("@org",)), (("@cash_register", "shift"), ("@warehouse",)),
                       (("receipt_number", "in_shift_report"), ("tax_mode", "retail_report"))],
}

REF_NAMES = {
    "org": "Организация", "partner": "Контрагент", "contract": "Договор", "warehouse": "Склад",
    "destination": "Склад-получатель", "department": "Подразделение", "item": "Номенклатура",
    "unit": "Ед.", "result": "Готовый комплект", "result_unit": "Единица комплекта",
    "output_item": "Продукция из строк выпуска", "employee": "Физическое лицо", "expense": "Статья затрат",
    "currency": "Валюта",
    "group": "Номенклатурная группа", "income": "Статья доходов", "price_type": "Тип цен",
    "bank_account": "Банковский счёт", "cash_register": "Касса ККМ",
    "acquirer": "Банк-эквайер", "acquirer_contract": "Договор эквайринга",
}
SHORT_NAMES = {
    "number": "Номер", "date": "от", "time": "Время", "account": "Учёт",
    "income_account": "Доходы", "cost_account": "Расходы", "vat_account": "НДС",
    "handover_account": "Передача", "content": "Содержание услуги",
}
ROW_ERROR_LABELS = {"unit": "Единица измерения", "price": "Цена", "line_sum": "Сумма", "vat": "Ставка НДС"}
TITLES = {"production": "Продукция", "production-material": "Материалы", "assembly": "Комплектующие",
          "service": "Услуги", "consume": "Материалы", "staff": "Материалы"}


def reference_choices(references):
    menus, labels = {}, {}
    for kind, cards in references.items():
        names = Counter(card.name for card in cards)
        options = [(card, f"{card.name} · {card.code}" if names[card.name] > 1 and card.code else card.name)
                   for card in cards]
        duplicates = Counter(label for _, label in options)
        for card, label in options:
            if duplicates[label] > 1:
                label += f" · {str(card.uid)[:8]}"
            menus.setdefault(kind, []).append((card, label))
            labels[(kind, str(card.uid))] = label
    return menus, labels


class FormLayout:
    def __init__(self, form, labels, *, kind):
        self.form, self.labels, self.kind = form, labels, kind
        self.used = {"DELETE"}
        self.hidden = {}

    def controls(self, names):
        return [control for name in names if (control := self.control(name))]

    def control(self, name):
        if name.startswith("#"):
            return {"output": name[1:]}
        if not name.startswith("@"):
            if name not in self.form.fields:
                return None
            self.used.add(name)
            field = self.form[name]
            return {"field": field, "label": SHORT_NAMES.get(name, field.label), "key": name}
        role = name[1:]
        key = role + "_id"
        if key not in self.form.fields:
            return None
        ident = self.form[key]
        list_id = ident.field.widget.attrs.get("list", "")
        kind = "output_item" if role == "output_item" else list_id.removeprefix("one-c-ref-")
        name_field = self.form[role + "_name"] if role + "_name" in self.form.fields else None
        related = [key, role + "_name", role + "_code"]
        if role == "bank_account":
            related.append("bank_account_number")
        for field in related:
            if field in self.form.fields:
                self.hidden[field] = self.form[field]
        self.used.update(related)
        raw = str(ident.value() or "")
        value = self.labels.get((kind, raw)) or (name_field.value() if name_field else None)
        label = "Поставщик" if self.kind == "supplier" and role == "partner" else REF_NAMES[role]
        if self.kind == "transfer" and role == "warehouse":
            label = "Склад-отправитель"
        if self.kind == "production" and role == "department":
            label = "Подразделение затрат"
        if self.kind == "counts" and role == "employee":
            label = "Ответственное лицо"
        errors = tuple(dict.fromkeys(error for field in related if field in self.hidden for error in self.hidden[field].errors))
        return {"field": ident, "ref": kind, "label": label, "value": value or "",
                "errors": errors, "key": role}

    def details(self):
        return [field for field in self.form if field.name not in self.used]


def header_layout(header, labels, *, linked=False, editable=True, manual_warehouses=None):
    layout = FormLayout(header, labels, kind=header.kind)
    rows = [(layout.controls(left), layout.controls(right)) for left, right in HEADERS[header.kind]]
    if editable and manual_warehouses:
        for left, right in rows:
            for control in (*left, *right):
                if control["key"] in manual_warehouses:
                    control.update(manual_warehouse=True, warehouse_choices=manual_warehouses[control["key"]],
                                   selected_id=str(control["field"].value() or ""))
    payment = []
    if header.kind in {"retail-receipt", "retail-report"}:
        names = ("card_paid", "@acquirer", "@acquirer_contract")
        controls = layout.controls(names if header.kind == "retail-report" else ("cash_paid", *names))
        payment = {"controls": controls, "has_errors": any(c.get("errors") or c["field"].errors for c in controls)}
    footer = layout.controls(("comment", "primary_total", "primary_vat") if header.kind == "supplier" else ("comment",))
    material_settings = layout.controls(("existing_consumption",))
    extra = layout.controls(("@currency",))
    if extra and (not extra[0]["value"] or extra[0]["errors"]):
        if editable:
            rows.append((extra, []))
        extra = []
    conditional = []
    if header.kind == "sale":
        conditional.append(("sale_format", "upd", ("invoice_number", "invoice_date")))
        if linked:
            conditional.append(("includes_vat", "false", ("source_net_confirmed",)))
        else:
            layout.used.add("source_net_confirmed")
            layout.hidden["source_net_confirmed"] = header["source_net_confirmed"]
    conditional = [
        {"field": header[field].html_name, "value": value, "controls": layout.controls(names),
         "visible": header[field].value() == value or any(header[name].errors for name in names)}
        for field, value, names in conditional
    ]
    details = layout.details()
    if not editable:
        details = [field for field in details if field.value() not in ("", None) and field.value() is not False]
    return {"rows": rows, "details": details, "extra": extra, "hidden": layout.hidden.values(), "conditional": conditional,
            "details_error": any(field.errors for field in details),
            "footer": footer, "payment": payment, "material_settings": material_settings,
            "material_settings_error": any(c["field"].errors for c in material_settings)}


def row_layout(form, labels, kind, manual=None, sources=()):
    layout = FormLayout(form, labels, kind=kind)
    cells = [{"style": style, "controls": layout.controls(names), "caption": style == "accounts" and len(names) > 1}
             for _, style, *names in TABLES[kind]]
    details = layout.details()
    errors = {}
    origin = form["origin"].value() if "origin" in form.fields else None
    origin = int(origin) if str(origin).isascii() and str(origin).isdecimal() and len(str(origin)) < 4 else None
    manual = (manual or {}).get(origin, ())
    source = sources[origin] if manual else {}
    for cell in cells:
        for control in cell["controls"]:
            if not (field := control.get("field")):
                continue
            if manual and control["key"] in {"item", "unit"}:
                control.update(manual=manual, selected_id=str(field.value() or ""), original_quantity=source["quantity"])
            messages = control["errors"] if control.get("ref") else field.errors
            name = ROW_ERROR_LABELS.get(control["key"], control["label"] if control.get("ref") else field.label)
            description_ids = []
            for message in messages:
                issue = errors.setdefault(message, {
                    "id": f"one-c-error-{form.prefix}-{len(errors)}", "labels": [], "message": message,
                })
                if name not in issue["labels"]:
                    issue["labels"].append(name)
                description_ids.append(issue["id"])
            control["error_ids"] = " ".join(description_ids)
    return {"form": form, "cells": cells, "details": details, "hidden": layout.hidden.values(),
            "detail_error": any(field.errors for field in details),
            "has_error": bool(form.errors), "has_captions": any(cell["caption"] for cell in cells),
            "cell_errors": errors.values(), "source_name": source.get("name", "")}


def table_layout(formset, labels, kind, *, manual=None, sources=()):
    return {
        "formset": formset, "kind": kind, "title": TITLES.get(kind, "Товары"),
        "columns": [{"label": label, "style": style} for label, style, *_ in TABLES[kind]],
        "colspan": len(TABLES[kind]) + 2,
        "rows": [row_layout(form, labels, kind, manual, sources) for form in formset.forms],
        "empty": row_layout(formset.empty_form, labels, kind),
        "has_errors": bool(formset.total_error_count()),
        "commercial": kind in COMMERCIAL,
        "retail": kind in {"retail-receipt", "retail-report"},
        "show_total": kind in COMMERCIAL | {"counts", "production", "surplus", "writeoff"},
    }
