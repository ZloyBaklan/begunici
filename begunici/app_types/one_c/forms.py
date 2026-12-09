import re
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.forms import BaseFormSet, formset_factory

from .manual_lines import selected_manual_choice
from .references import REF_ALIASES, line_binding, row_binding_initial

RETAIL = {"retail-receipt", "retail-report"}
COMMERCIAL = {"sale", "service", "supplier", "customer"} | RETAIL
PRICED = COMMERCIAL | {"prices", "counts", "surplus", "production"}
STOCK_TYPES = [
    ("СырьеИМатериалы", "Сырьё и материалы"), ("СобственныеТовары", "Собственные товары"),
    ("ГотоваяПродукция", "Готовая продукция"), ("ПрочиеМатериалы", "Прочие материалы"),
    ("ИнвентарьИХозяйственныеПринадлежности", "Инвентарь и хозяйственные принадлежности"),
    ("ПокупныеПолуфабрикатыИКомплектующие", "Покупные полуфабрикаты и комплектующие"),
    ("ПокупныеИзделия", "Покупные изделия"), ("Топливо", "Топливо"), ("ЗапасныеЧасти", "Запасные части"),
]
TAX_RATES = [("none", "Без НДС")] + [(str(rate), f"{rate}%") for rate in (0, 5, 7, 10, 20, 22)]
VAT_KINDS = [("Общая", "Общая"), ("Пониженная", "Пониженная"), ("Нулевая", "Нулевая"), ("БезНДС", "Без НДС")]
PARTY_TYPES = [("ЮридическоеЛицо", "Юридическое лицо"), ("ФизическоеЛицо", "Физическое лицо"), ("ip", "ИП")]
MAX_MATERIALS = 20
PLACEMENTS = [("ОблагаетсяНДС", "Облагается НДС"), ("НеОблагаетсяНДС", "Не облагается НДС")]
DAY = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
XML_TEXT = re.compile(r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
FIELD_ERRORS = {
    "required": "Необходимо заполнить",
    "invalid_choice": "Выберите вариант из списка.",
    "max_length": "Не более %(limit_value)d символов.",
    "min_value": "Значение должно быть не меньше %(limit_value)s.",
    "max_value": "Значение должно быть не больше %(limit_value)s.",
    "max_digits": "Не более %(max)d цифр.",
    "max_decimal_places": "Не более %(max)d знаков после запятой.",
    "max_whole_digits": "Не более %(max)d цифр перед запятой.",
    "null_characters_not_allowed": "Недопустимый символ в тексте.",
}
INVALID_FORMATS = (
    (forms.DateField, "Введите корректную дату."),
    (forms.TimeField, "Введите корректное время."),
    (forms.DecimalField, "Введите число."),
    (forms.IntegerField, "Введите целое число."),
    (forms.UUIDField, "Выберите карточку из списка."),
)


class DocumentFormSet(BaseFormSet):
    default_error_messages = {
        "missing_management_form": "Не удалось прочитать строки. Обновите страницу и попробуйте снова.",
        "too_few_forms": "Добавьте хотя бы одну строку.",
        "too_many_forms": "Допустимо не более %(num)d строк.",
    }


def valid_xml_text(value):
    if XML_TEXT.search(value):
        raise ValidationError("Текст содержит символ, недопустимый в XML.")


def ref_uuid(value):
    if not value.int:
        raise ValidationError("Укажите непустой UUID из 1С.")


class EntryForm(forms.Form):
    def __init__(self, *args, finalize=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.finalize = finalize

    def text(self, key, label, size=150, *, needed=True, widget=None):
        self.fields[key] = forms.CharField(label=label, max_length=size, required=self.finalize and needed,
                                           widget=widget, validators=[valid_xml_text])
        self.mark_required(key, needed)

    def ref(self, key, label, *, name=True, needed=True):
        self.fields[f"{key}_id"] = forms.UUIDField(
            label=f"{label}: UUID в 1С", required=self.finalize and needed, validators=[ref_uuid],
        )
        self.fields[f"{key}_id"].widget.attrs["list"] = "one-c-ref-" + REF_ALIASES.get(key, key)
        self.mark_required(f"{key}_id", needed)
        if name:
            self.text(f"{key}_name", f"{label}: наименование", needed=needed)

    def choose(self, key, label, choices, *, needed=True):
        self.fields[key] = forms.ChoiceField(
            label=label, choices=[("", "Выберите…"), *choices], required=self.finalize and needed,
        )
        self.mark_required(key, needed)

    def decimal(self, key, label, places=3, *, zero=False, needed=True):
        self.fields[key] = forms.DecimalField(
            label=label, max_digits=12, decimal_places=places,
            min_value=Decimal(0 if zero else 1).scaleb(-places), required=self.finalize and needed,
        )
        self.mark_required(key, needed)

    def date(self, key, label, *, needed=True):
        self.fields[key] = forms.DateField(label=label, widget=DAY, input_formats=["%Y-%m-%d"],
                                           required=self.finalize and needed)
        self.mark_required(key, needed)

    def mark_required(self, key, needed):
        if needed:
            self.fields[key].one_c_required = True
            self.fields[key].widget.attrs["data-one-c-required"] = "true"

    def style(self):
        for field in self.fields.values():
            field.error_messages.update(FIELD_ERRORS)
            for field_type, message in INVALID_FORMATS:
                if isinstance(field, field_type):
                    field.error_messages["invalid"] = message
                    break
            field.widget.attrs["class"] = ("form-select" if isinstance(field.widget, forms.Select) else
                                           "form-check-input" if isinstance(field.widget, forms.CheckboxInput) else "form-control")
            if field.disabled:
                field.widget.attrs["readonly"] = True


class HeaderForm(EntryForm):
    def __init__(self, *args, kind, expense_choices=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.kind = kind
        self.text("number", "Номер документа для 1С", 100)
        self.date("date", "Дата документа")
        self.fields["time"] = forms.TimeField(
            label="Время документа", required=False,
            widget=forms.TimeInput(format="%H:%M:%S", attrs={"type": "time", "step": "1"}),
        )
        if kind == "sale":
            self.choose("sale_format", "Вид документа", [("goods", "Товарная накладная"), ("upd", "УПД со счётом-фактурой")])
            self.text("invoice_number", "Номер счёта-фактуры для УПД", 100, needed=False)
            self.date("invoice_date", "Дата счёта-фактуры для УПД", needed=False)
        for key in ("number", "date"):
            self.fields[key].widget.attrs["autocomplete"] = "off"
        if kind != "prices":
            self.ref("org", "Организация")
            self.text("org_inn", "Организация: ИНН", 12, needed=False)
            self.text("org_kpp", "Организация: КПП", 9, needed=False)
        if kind not in {"prices", "service", "customer"}:
            self.ref("warehouse", "Склад-отправитель" if kind == "transfer" else "Склад")
        if kind == "transfer":
            self.ref("destination", "Склад-получатель")
            self.choose("tax_mode", "Перемещение под деятельность", PLACEMENTS)
        if kind in {"production", "staff", "consume", "supplier", "retail-report"}:
            self.ref("department", "Подразделение", needed=kind != "supplier")
        if kind in {"consume", "production", "staff"}:
            self.text("expense_account", "Счёт затрат", 20)
        if kind == "production":
            self.fields["existing_consumption"] = forms.TypedChoiceField(
                label="Расход кормов (выберите документ о списании)", choices=[("", "Не выбрано"), *expense_choices],
                coerce=int, empty_value=None, required=False,
            )
        if kind == "consume":
            self.ref("expense", "Статья затрат")
        if kind == "assembly":
            self.ref("result", "Готовый комплект")
            self.ref("result_unit", "Единица комплекта", name=False)
            self.text("result_unit_code", "Единица комплекта: код ОКЕИ", 3)
            self.text("result_unit_name", "Единица комплекта: обозначение", 25)
            self.decimal("result_quantity", "Количество комплектов")
            self.choose("result_stock_type", "Тип запасов комплекта", STOCK_TYPES)
            self.text("result_account", "Счёт учёта комплекта", 20)
        if kind == "counts":
            self.date("from_date", "Начало инвентаризации")
            self.date("to_date", "Окончание инвентаризации")
            self.text("reason", "Причина инвентаризации")
            self.text("order_kind", "Вид документа-основания", needed=False)
            self.text("order_number", "Номер документа-основания", needed=False)
            self.date("order_date", "Дата документа-основания", needed=False)
            self.ref("employee", "Ответственное лицо", needed=False)
        if kind in {"surplus", "writeoff"}:
            self.text("basis", "Основание", 250, needed=False)
        if kind == "surplus":
            self.ref("income", "Статья доходов", needed=False)
        if kind in {"prices", "retail-report"}:
            self.ref("price_type", "Тип цен")
        if kind in COMMERCIAL | {"prices", "production"}:
            self.ref("currency", "Российский рубль", name=False)
        if kind in COMMERCIAL - RETAIL:
            self.ref("partner", "Поставщик" if kind == "supplier" else "Покупатель")
            self.choose("partner_type", "Вид контрагента", PARTY_TYPES)
            self.text("partner_inn", "Контрагент: ИНН", 12, needed=False)
            self.text("partner_kpp", "Контрагент: КПП", 9, needed=False)
            self.ref("contract", "Договор")
            self.choose("includes_vat", "НДС в цене", [("true", "Включён"), ("false", "Не включён")])
            self.decimal("primary_total", "Итого по первичному документу, ₽", 2, needed=kind == "supplier", zero=True)
            self.decimal("primary_vat", "НДС по первичному документу, ₽", 2, needed=False, zero=True)
        if kind == "sale":
            self.fields["source_net_confirmed"] = forms.BooleanField(
                label="Подтверждаю: суммы исходной накладной указаны без НДС", required=False,
            )
        if kind in {"sale", "service", "supplier"} | RETAIL:
            self.choose("tax_mode", "Налогообложение операции", PLACEMENTS if kind == "supplier" else [
                ("ПродажаОблагаетсяНДС", "Облагается НДС"), ("ПродажаНеОблагаетсяНДС", "Не облагается НДС"),
            ])
        if kind == "supplier":
            self.text("incoming_number", "Номер накладной поставщика", 100)
            self.date("incoming_date", "Дата накладной поставщика")
            self.fields["incoming_upd"] = forms.BooleanField(label="Документ поставщика — УПД", required=False)
        if kind == "customer":
            self.ref("bank_account", "Банковский счёт организации", name=False)
            self.text("bank_account_number", "Номер банковского счёта", 34)
            self.choose("delivery", "Доставка", [("Самовывоз", "Самовывоз"), ("ДоКлиента", "Доставка до клиента")])
        if kind in RETAIL:
            self.ref("cash_register", "Касса ККМ")
            self.decimal("cash_paid", "Оплата наличными, ₽", places=2, zero=True)
            self.decimal("card_paid", "Оплата картой, ₽", places=2, zero=True)
            self.ref("acquirer", "Банк-эквайер", needed=False)
            self.ref("acquirer_contract", "Договор эквайринга", needed=False)
        if kind in RETAIL:
            self.text("shift", "Номер кассовой смены", 60)
        if kind == "retail-receipt":
            self.text("receipt_number", "Номер чека ККМ", 60)
            self.choose("in_shift_report", "Чек включён в проведённый отчёт в 1С", [("true", "Да"), ("false", "Нет")])
            self.fields["retail_report"] = forms.IntegerField(label="Номер карточки отчёта о розничных продажах", min_value=1, required=False)
        self.text("comment", "Комментарий", 4000, needed=False, widget=forms.Textarea(attrs={"rows": 2}))
        self.style()
        if kind == "production":
            self.fields["existing_consumption"].error_messages["invalid_choice"] = (
                "Выберите подтверждённый расход кормов за дату выпуска."
            )

    def clean(self):
        data = super().clean()
        if data.get("warehouse_id") and data["warehouse_id"] == data.get("destination_id"):
            self.add_error("destination_id", "Склады отправителя и получателя должны различаться.")
        if data.get("from_date") and data.get("to_date") and data["from_date"] > data["to_date"]:
            self.add_error("to_date", "Дата окончания не может быть раньше начала.")
        if self.finalize and data.get("sale_format") == "upd":
            if not data.get("invoice_number"):
                self.add_error("invoice_number", "Укажите номер счёта-фактуры.")
            if not data.get("invoice_date"):
                self.add_error("invoice_date", "Укажите дату счёта-фактуры.")
            elif data.get("date") and data["invoice_date"] < data["date"]:
                self.add_error("invoice_date", "Дата счёта-фактуры не может быть раньше даты реализации.")
        if self.finalize and data.get("card_paid"):
            for name in ("acquirer_id", "acquirer_name", "acquirer_contract_id", "acquirer_contract_name"):
                if not data.get(name):
                    self.add_error(name, "Заполните реквизиты оплаты картой.")
        if self.finalize and data.get("in_shift_report") == "true" and not data.get("retail_report"):
            self.add_error("retail_report", "Укажите отчёт этой смены, уже загруженный и проведённый в 1С.")
        if bool(data.get("department_id")) != bool(data.get("department_name")):
            self.add_error("department_id" if not data.get("department_id") else "department_name",
                           "Заполните оба поля или оставьте подразделение пустым.")
        for key in ("org_inn", "partner_inn", "org_kpp", "partner_kpp", "bank_account_number"):
            digits = data.get(key)
            length = {10, 12} if key.endswith("_inn") else ({9} if key.endswith("_kpp") else {20})
            if digits and (not digits.isascii() or not digits.isdecimal() or len(digits) not in length):
                self.add_error(key, "Проверьте количество цифр и формат реквизита.")
        return data


class LineForm(EntryForm):
    def __init__(self, *args, kind, source_rows=(), **kwargs):
        super().__init__(*args, **kwargs)
        if source_rows:
            self.fields["origin"] = forms.TypedChoiceField(label="Строка исходного документа", choices=[
                ("", "Без привязки"),
                *((i, f'{i + 1}. {row["name"]}') for i, row in enumerate(source_rows)),
            ], coerce=int, empty_value=None, required=False)
        self.ref("item", "Номенклатура")
        self.text("item_code", "Код номенклатуры в 1С", 32, needed=False)
        if kind not in {"prices", "service"}:
            self.ref("unit", "Единица измерения", name=False)
            self.text("unit_code", "Код ОКЕИ", 3)
            self.text("unit_name", "Обозначение единицы", 25)
        if kind != "prices":
            self.decimal("quantity", "Фактическое количество" if kind == "counts" else "Количество",
                         zero=kind == "counts")
        if kind == "counts":
            self.decimal("book_quantity", "Количество по учёту", zero=True)
        if kind in PRICED:
            self.decimal("price", "Плановая цена, ₽" if kind == "production" else "Цена, ₽",
                         places=2, zero=True)
        if kind == "writeoff":
            self.decimal("price", "Цена, ₽", 2, needed=False, zero=True)
        if kind in COMMERCIAL | {"counts", "surplus", "production", "writeoff"}:
            self.decimal("line_sum", "Сумма строки по документу, ₽", 2,
                         needed=kind in {"supplier", "sale", "counts"}, zero=True)
            self.decimal("price_quantity", "Количество в единице цены", needed=False)
            self.text("price_basis", "Единица цены", 40, needed=False)
            self.text("sum_reason", "Причина расхождения суммы", 250, needed=False)
        if kind == "counts":
            self.decimal("book_sum", "Стоимость по учёту, ₽", 2, zero=True)
        if kind == "supplier":
            self.choose("purchase_tax_mode", "Закупка под деятельность", PLACEMENTS)
        if kind == "service":
            self.text("content", "Содержание услуги", 250, needed=False)
        if kind not in {"prices", "service", "retail-receipt"}:
            self.choose("stock_type", "Тип запасов", STOCK_TYPES)
        if kind not in {"prices", "service", "customer", "retail-receipt"}:
            self.text("account", "Счёт учёта", 20)
        if kind in {"consume", "production", "production-material"}:
            self.ref("group", "Номенклатурная группа")
        if kind == "production-material":
            self.ref("expense", "Статья затрат")
            self.ref("output_item", "Продукция из строк выпуска", name=False)
            self.fields["output_item_id"].widget.attrs["list"] = "one-c-output-items"
        if kind == "staff":
            self.ref("employee", "Сотрудник", name=False)
            self.text("employee_name", "Сотрудник: ФИО")
            self.text("purpose", "Назначение использования")
            self.text("handover_account", "Счёт передачи", 20)
            self.ref("expense", "Статья затрат")
        if kind in COMMERCIAL:
            self.choose("vat", "Ставка НДС по документу", TAX_RATES)
            self.choose("vat_kind", "Вид ставки в 1С", VAT_KINDS, needed=False)
            self.decimal("vat_sum", "НДС строки по документу, ₽", 2, needed=False, zero=True)
        if kind in {"sale", "service", "retail-report"}:
            for key, label in (("income_account", "Счёт доходов"), ("cost_account", "Счёт расходов"),
                               ("vat_account", "Счёт НДС")):
                self.text(key, label, 20, needed=kind in {"sale", "retail-report"} and key != "vat_account")
        self.style()
        if source_rows:
            for keys, label in (
                (("item_id", "item_name"), "Выберите карточку номенклатуры 1С."),
                (("unit_id", "unit_name", "unit_code"), "Выберите единицу учёта 1С."),
            ):
                for key in keys:
                    if key in self.fields:
                        self.fields[key].error_messages["required"] = label

    def clean(self):
        data = super().clean()
        if data.get("unit_code") and not re.fullmatch(r"[0-9]{3}", data["unit_code"]):
            self.add_error("unit_code", "Введите трёхзначный код ОКЕИ.")
        if bool(data.get("price_quantity")) != bool(data.get("price_basis")):
            self.add_error("price_basis" if not data.get("price_basis") else "price_quantity",
                           "Укажите единицу цены и количество в этой единице.")
        if self.finalize and data.get("vat") == "7" and not data.get("vat_kind"):
            self.add_error("vat_kind", "Укажите вид ставки 7% как в первичном документе 1С.")
        if data.get("vat") and data.get("vat_kind"):
            allowed = {"none": {"БезНДС"}, "0": {"Нулевая"}}.get(data["vat"], {"Общая", "Пониженная"})
            if data["vat_kind"] not in allowed:
                self.add_error("vat_kind", "Вид ставки не соответствует выбранному НДС.")
        if data.get("vat") in {"none", "0"} and data.get("vat_sum"):
            self.add_error("vat_sum", "Для нулевой ставки или операции без НДС налог должен быть нулевым.")
        if self.finalize and "purchase_tax_mode" in self.fields and data.get("vat") not in {None, "", "0", "none"}:
            if data.get("vat_sum") is None:
                self.add_error("vat_sum", "Укажите НДС строки из документа поставщика.")
        return data


def row_initial(source, bindings, kind):
    return [{
        "origin": i, "item_name": row["name"], "quantity": row["quantity"],
        "unit_code": row["unit_code"], "unit_name": row["unit_name"], "price": row["price"],
        "line_sum": row["total"],
    } | row_binding_initial(row, line_binding(row, bindings), kind)
        | row.get("initial", {})
        for i, row in enumerate(source.get("rows", []))]


def row_limit(kind, *, linked=False):
    return 100


def material_formset(document, data=None, *, finalize=False):
    return formset_factory(
        LineForm, formset=DocumentFormSet, can_delete=True, extra=0, max_num=MAX_MATERIALS,
        validate_max=True, absolute_max=MAX_MATERIALS + 1,
    )(data, initial=document.form_data.get("materials", []), prefix="materials", form_kwargs={
        "kind": "production-material", "finalize": finalize,
    })


def remaining_rows(formset):
    return [row for row in formset.cleaned_data if row and not row.get("DELETE")]


def validate_materials(materials, outputs):
    item_ids = {row["item_id"] for row in outputs}
    for form in materials:
        data = form.cleaned_data
        if data and not data.get("DELETE") and data["output_item_id"] not in item_ids:
            form.add_error("output_item_id", "Выберите продукцию из строк выпуска.")
        elif data and not data.get("DELETE") and sum(row["item_id"] == data["output_item_id"] for row in outputs) > 1:
            form.add_error("output_item_id", "Эта продукция встречается в нескольких строках. Для связи с сырьём нужна одна строка выпуска.")
    return not any(materials.errors)


def line_formset(document, data=None, *, finalize=False, bindings=None):
    initial = document.form_data.get("lines", row_initial(document.source, bindings or {}, document.kind))
    sources = document.source.get("rows", [])
    limit = row_limit(document.kind, linked=bool(sources))
    return formset_factory(
        LineForm, formset=DocumentFormSet, can_delete=True, extra=0 if initial else 1,
        min_num=1 if finalize else 0, validate_min=finalize, max_num=limit, validate_max=True, absolute_max=limit + 1,
    )(data, initial=initial, prefix="rows", form_kwargs={
        "kind": document.kind, "source_rows": sources, "finalize": finalize,
    })


def validate_lines(document, header, rows, bindings, manual=None):
    sources = document.source.get("rows", [])
    kind = document.kind
    strict = bool(sources)
    by_origin = {}
    invalid_choices = set()
    seen_prices = 0
    for form in rows.forms:
        row = form.cleaned_data
        if not row or row.get("DELETE"):
            continue
        origin = row.get("origin")
        if strict and origin is None:
            form.add_error("origin", "Выберите исходную строку.")
        if row.get("vat") not in {"none", None, ""} and header.get("tax_mode") == "ПродажаНеОблагаетсяНДС":
            form.add_error("vat", "Ставка НДС не совпадает с налогообложением документа.")
        if kind in {"sale", "service", "retail-report"} and row.get("vat") not in {"none", "0", None, ""} and not row.get("vat_account"):
            form.add_error("vat_account", "Укажите счёт НДС.")
        if not strict or origin is None:
            continue
        source = sources[origin]
        if kind == "prices":
            seen_prices += 1
            if row.get("price") != Decimal(source["price"]):
                form.add_error("price", "Передайте сохранённую цену каталога. Для другой цены создайте ручную установку.")
            continue
        binding = line_binding(source, bindings, row.get("unit_code"))
        if not binding and (choices := (manual or {}).get(origin)):
            binding = selected_manual_choice(choices, row)
            if not binding:
                field = "unit_id" if any(choice.card.uid == row.get("item_id") for choice in choices) else "item_id"
                form.add_error(field, "Выберите карточку КК-60 и соответствующую ей единицу учёта.")
                invalid_choices.add(origin)
                continue
        actual_code = binding.unit.code if binding and binding.unit else source["unit_code"]
        if actual_code and row.get("unit_code") != actual_code:
            form.add_error("unit_code", f"Код единицы для этой строки: {actual_code}.")
        quantity = source["quantity"]
        if kind in {"sale", "customer"} and not quantity:
            quantity = {"166": source.get("weight"), "796": source.get("count")}.get(row.get("unit_code"))
            if not quantity:
                form.add_error("unit_code", "Используйте кг или шт. в соответствии с количеством в накладной.")
        if source["price"] and kind == "sale" and row.get("price") != Decimal(source["price"]):
            form.add_error("price", "Цена должна совпадать с сохранённой ценой накладной.")
        if source["total"] and kind == "sale":
            if row.get("line_sum") != Decimal(source["total"]):
                form.add_error("line_sum", "Передайте сохранённую сумму исходной накладной.")
            if header.get("includes_vat") == "false" and row.get("vat") not in {"0", "none"} and not header.get("source_net_confirmed"):
                form.add_error("vat", "Подтвердите, что исходная накладная содержит суммы без НДС.")
        if document.source.get("inventory") and row.get("line_sum") != Decimal(source["total"]):
            form.add_error("line_sum", "Стоимость должна совпадать с расхождением по инвентаризации.")
        if quantity and row.get("quantity") is not None:
            factor = binding.factor if binding else 1
            by_origin.setdefault(origin, []).append((form, row["quantity"], Decimal(quantity) * factor, row.get("item_id")))
    if strict and kind == "prices" and seen_prices != 1:
        raise ValidationError("Настройка по каталогу выгружает ровно одну выбранную позицию.")
    if strict and kind != "prices":
        for origin, source in enumerate(sources):
            if origin in invalid_choices:
                continue
            group = by_origin.get(origin, [])
            if not group:
                raise ValidationError(f'Нет подтверждённого количества по строке «{source["name"]}».')
            if len(group) > 1 and (kind != "consume" or len({entry[3] for entry in group}) != 1):
                group[0][0].add_error("origin", "Разделять строку можно лишь для расхода одного материала.")
            if kind == "customer" and sum(entry[1] for entry in group) > group[0][2]:
                group[0][0].add_error("quantity", f"Количество к выставлению не может превышать {group[0][2]:f}.")
            elif kind != "customer" and sum(entry[1] for entry in group) != group[0][2]:
                group[0][0].add_error("quantity", f"Суммарное количество для исходной строки: {group[0][2]:f}.")
    return not any(rows.errors)
