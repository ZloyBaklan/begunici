from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid5
from xml.etree import ElementTree as ET

from django.core.exceptions import ValidationError
from django.utils import timezone

from .forms import COMMERCIAL, RETAIL
from .registry import OPERATIONS

ED = "http://v8.1c.ru/edi/edi_stnd/EnterpriseData/1.20"
MESSAGE = "http://www.1c.ru/SSL/Exchange/Message"
ET.register_namespace("ed", ED)
ET.register_namespace("msg", MESSAGE)


def element(parent, name, value=None, ns=ED):
    child = ET.SubElement(parent, f"{{{ns}}}{name}")
    if value is not None:
        child.text = format(value, "f") if isinstance(value, Decimal) else str(value)
    return child


def optional(parent, name, value):
    if value not in (None, ""):
        return element(parent, name, value)
    return None


def reference(parent, name, data, prefix, *, kind=None):
    ref = element(parent, name)
    element(ref, "Ссылка", data[f"{prefix}_id"])
    if prefix == "item":
        optional(ref, "КодВПрограмме", data.get("item_code"))
    element(ref, "ФИО" if prefix == "employee" else "Наименование", data[f"{prefix}_name"])
    if kind:
        optional(ref, "ИНН", data.get(f"{prefix}_inn"))
        optional(ref, "КПП", data.get(f"{prefix}_kpp"))
        element(ref, "ЮридическоеФизическоеЛицо", kind)
    return ref


def classifier(parent, name, uid, code, label):
    ref = element(parent, name)
    element(ref, "Ссылка", uid)
    definition = element(ref, "ДанныеКлассификатора")
    element(definition, "Код", code)
    element(definition, "Наименование", label)


def currency(parent, name, data):
    classifier(parent, name, data["currency_id"], "643", "руб.")


def org(parent, data, name="Организация"):
    reference(parent, name, data, "org", kind="ЮридическоеЛицо")


def partner(parent, data):
    is_ip = data["partner_type"] == "ip"
    node = reference(parent, "Контрагент", data, "partner", kind="ФизическоеЛицо" if is_ip else data["partner_type"])
    if is_ip:
        element(node, "ИндивидуальныйПредприниматель", "true")


def agreement(parent, data, sale, name="Договор"):
    contract = element(parent, name)
    element(contract, "Ссылка", data["contract_id"])
    element(contract, "ВидДоговора", "СПокупателем" if sale else "СПоставщиком")
    org(contract, data)
    partner(contract, data)
    currency(contract, "ВалютаВзаиморасчетов", data)
    element(contract, "РасчетыВУсловныхЕдиницах", "false")
    element(contract, "Наименование", data["contract_name"])


def settlement(parent, data, sale):
    mutual = element(parent, "ДанныеВзаиморасчетов")
    agreement(mutual, data, sale)
    currency(mutual, "ВалютаВзаиморасчетов", data)
    element(mutual, "КурсВзаиморасчетов", "1")
    element(mutual, "КратностьВзаиморасчетов", "1")
    element(mutual, "РасчетыВУсловныхЕдиницах", "false")


def expenses(parent, data, line=None):
    node = element(parent, "ДанныеЗатрат")
    element(node, "СчетЗатрат", data["expense_account"])
    reference(node, "ПодразделениеЗатрат", data, "department")
    if line is not None:
        reference(node, "СтатьяЗатрат", line if line.get("expense_id") else data, "expense")
        if line.get("group_id"):
            reference(node, "ГруппаАналитическогоУчетаНоменклатуры", line, "group")


def money(value):
    rounded = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if abs(rounded) >= Decimal("10000000000000"):
        raise ValidationError("Итоговая сумма превышает допустимый размер EnterpriseData.")
    return rounded


def has_value(value):
    return value not in (None, "")


def computed_line_amount(row):
    return money(Decimal(row.get("price_quantity") or row["quantity"]) * Decimal(row["price"]))


def line_amount(row):
    supplied = row.get("line_sum")
    return money(Decimal(supplied)) if has_value(supplied) else computed_line_amount(row)


def book_amount(row):
    supplied = row.get("book_sum")
    return money(Decimal(supplied)) if has_value(supplied) else money(Decimal(row["book_quantity"]) * Decimal(row["price"]))


def vat_amount(row, data):
    if has_value(row.get("vat_sum")):
        return money(Decimal(row["vat_sum"]))
    if row["vat"] == "none":
        return Decimal("0.00")
    pct = Decimal(row["vat"])
    divisor = Decimal(100) + pct if data["includes_vat"] == "true" else Decimal(100)
    return money(line_amount(row) * pct / divisor)


def commercial_total(rows, data):
    total = sum((line_amount(row) for row in rows), Decimal(0))
    # EnterpriseData rows contain the price basis; the document total always includes VAT.
    if data["includes_vat"] == "false":
        total += sum((vat_amount(row, data) for row in rows), Decimal(0))
    return money(total)


def verify_retail_payment(data, total):
    paid = Decimal(data["cash_paid"]) + Decimal(data["card_paid"])
    if total <= 0:
        raise ValidationError("Итог розничной продажи должен быть больше нуля.")
    if paid != total:
        raise ValidationError(f"Итог продажи {total:.2f} ₽, оплачено {paid:.2f} ₽. Расхождение: {abs(total - paid):.2f} ₽.")


def verify_totals(kind, data, rows):
    if kind not in COMMERCIAL | {"counts", "surplus", "production", "writeoff"}:
        return None
    amounts = []
    tax = Decimal("0.00")
    for i, row in enumerate(rows, 1):
        if kind == "writeoff" and not has_value(row.get("line_sum")) and not has_value(row.get("price")):
            continue
        actual = line_amount(row)
        from_linked_sale = kind == "sale" and row.get("origin") is not None
        if has_value(row.get("price")) and actual != computed_line_amount(row) and not row.get("sum_reason") and not from_linked_sale:
            raise ValidationError(f"Строка {i}: сумма первичного документа отличается от расчёта. Укажите причину.")
        if kind == "counts" and book_amount(row) != money(Decimal(row["book_quantity"]) * Decimal(row["price"])) and not row.get("sum_reason"):
            raise ValidationError(f"Строка {i}: стоимость по учёту отличается от расчёта. Укажите причину.")
        if row.get("price_quantity") and not has_value(row.get("line_sum")):
            raise ValidationError(f"Строка {i}: при другой единице цены укажите сумму по первичному документу.")
        if kind in COMMERCIAL:
            values = data if kind not in RETAIL else {**data, "includes_vat": "true"}
            actual_vat = vat_amount(row, values)
            expected_vat = vat_amount(row | {"vat_sum": None}, values)
            if actual_vat < 0 or actual_vat > actual or (row["vat"] in {"none", "0"} and actual_vat != 0):
                raise ValidationError(f"Строка {i}: НДС {actual_vat:.2f} ₽ недопустим для суммы {actual:.2f} ₽ и указанной ставки.")
            tax += actual_vat
            # A shift report can sum VAT already rounded on several receipts.
            if kind != "retail-report" and abs(actual_vat - expected_vat) > Decimal("0.01"):
                raise ValidationError(f"Строка {i}: НДС {actual_vat:.2f} ₽ не соответствует ставке. Расчёт: {expected_vat:.2f} ₽.")
            if has_value(row.get("vat_sum")) and actual_vat != expected_vat and not row.get("sum_reason"):
                raise ValidationError(f"Строка {i}: НДС по документу отличается от расчёта. Укажите причину.")
        amounts.append(actual)
    subtotal = money(sum(amounts, Decimal(0)))
    total = commercial_total(rows, data) if kind in COMMERCIAL - RETAIL else subtotal
    if kind in RETAIL:
        verify_retail_payment(data, total)
    if has_value(data.get("primary_total")) and Decimal(data["primary_total"]) != total:
        raise ValidationError(f"Итог первичного документа не совпадает с выгрузкой: {total:f} ₽.")
    if has_value(data.get("primary_vat")) and Decimal(data["primary_vat"]) != tax:
        raise ValidationError(f"НДС первичного документа не совпадает с выгрузкой: {tax:f} ₽.")
    return {"total": total, "vat": tax if kind in COMMERCIAL else None,
            "book": sum((book_amount(row) for row in rows), Decimal(0)) if kind == "counts" else None}


def vat(parent, row, data):
    rate = row["vat"]
    node = element(parent, "СтавкаНДС")
    if rate != "none":
        element(node, "Ставка", rate)
    element(node, "РасчетнаяСтавка", "false")
    element(node, "НеОблагается", "true" if rate == "none" else "false")
    element(node, "ВидСтавки", row.get("vat_kind") or {
        "none": "БезНДС", "0": "Нулевая", "5": "Общая", "20": "Общая", "22": "Общая", "10": "Пониженная",
    }.get(rate, "Пониженная"))
    if rate != "none":
        element(parent, "СуммаНДС", vat_amount(row, data))


def warehouse(parent, data, name="Склад", prefix="warehouse"):
    reference(parent, name, data, prefix)


def goods_fields(parent, data, row, kind, i, uid):
    if kind not in {"transfer", "prices"} | COMMERCIAL or kind in {"service"} | RETAIL:
        element(parent, "НомерСтрокиДокумента", i)
    holder = parent if kind == "service" else element(parent, "ДанныеНоменклатуры")
    reference(holder, "Номенклатура", row, "item")
    if kind == "prices":
        element(parent, "Цена", row["price"])
        return
    if kind != "service":
        classifier(parent, "ЕдиницаИзмерения", row["unit_id"], row["unit_code"], row["unit_name"])
    element(parent, "Количество", row["quantity"])
    if kind == "counts":
        element(parent, "КоличествоУчет", row["book_quantity"])
    if kind == "supplier":
        element(parent, "ЗакупкаПодДеятельность", row["purchase_tax_mode"])
    if kind in COMMERCIAL | {"counts", "surplus", "production"}:
        if kind == "production":
            element(parent, "Цена", row["price"])
        element(parent, "Сумма", line_amount(row))
        if kind == "counts":
            element(parent, "СуммаУчет", book_amount(row))
        if kind != "production":
            element(parent, "Цена", row["price"])
    if kind == "writeoff":
        if has_value(row.get("line_sum")) or has_value(row.get("price")):
            element(parent, "Сумма", line_amount(row))
        optional(parent, "Цена", row.get("price"))
    if kind in COMMERCIAL:
        vat(parent, row, data)
    if kind == "service":
        element(parent, "Содержание", row.get("content") or row["item_name"])
        element(parent, "ТипУслуги", "Собственные")
    elif kind == "production":
        element(parent, "СчетУчета", row["account"])
        reference(parent, "ГруппаАналитическогоУчетаНоменклатуры", row, "group")
        element(parent, "ТипЗапасов", row["stock_type"])
    elif kind != "retail-receipt":
        element(parent, "ТипЗапасов", row["stock_type"])
        if kind == "staff":
            reference(parent, "ФизическоеЛицо", row, "employee")
            element(parent, "НаименованиеНазначенияИспользования", row["purpose"])
        optional(parent, "СчетУчета", row.get("account"))
    if kind == "transfer":
        element(parent, "ПеремещениеПодДеятельность", data["tax_mode"])
    if kind in {"sale", "service"}:
        optional(parent, "СчетДоходов", row.get("income_account"))
        optional(parent, "СчетРасходов", row.get("cost_account"))
        optional(parent, "СчетУчетаНДСПоРеализации", row.get("vat_account"))
    if kind == "retail-report":
        optional(parent, "СчетУчетаНДСПоРеализации", row.get("vat_account"))
        element(parent, "СчетДоходов", row["income_account"])
        element(parent, "СчетРасходов", row["cost_account"])
    if kind in {"writeoff", "assembly", "production", "sale", "service"}:
        element(parent, "ИдентификаторСтроки", uuid5(uid, str(i)))
    if kind in {"consume", "staff"}:
        if kind == "staff":
            element(parent, "СчетПередачи", row["handover_account"])
        expenses(parent, data, row)


def status(parent, data, *, remember_number=False):
    shared = element(parent, "ОбщиеСвойстваОбъектовФормата")
    comment = data.get("comment", "")
    if remember_number and data["number"] not in comment:
        comment = f"Begunici № {data['number']}" + (f"\n{comment}" if comment else "")
    optional(shared, "Комментарий", comment)
    element(shared, "СостояниеОбъекта", "Черновик")


def sales_invoice(body, data, uid, total, rows):
    invoice = element(body, "Документ.СчетФактураВыданный")
    keys = element(invoice, "КлючевыеСвойства")
    element(keys, "Ссылка", uuid5(uid, "invoice"))
    element(keys, "Номер", data["invoice_number"])
    element(keys, "Дата", data["invoice_date"] + "T00:00:00")
    org(keys, data)
    currency(invoice, "Валюта", data)
    element(invoice, "Сумма", total)
    partner(invoice, data)
    agreement(invoice, data, True)
    element(invoice, "СуммаНДС", money(sum((vat_amount(row, data) for row in rows), Decimal(0))))
    element(invoice, "ВидСчетаФактуры", "НаРеализацию")
    element(invoice, "КодВидаОперации", "01")
    element(invoice, "Выставлен", "false")
    element(invoice, "СпособВыставления", "НаБумажномНосителе")
    row = element(element(invoice, "ДокументыОснования"), "Строка")
    source = element(element(row, "ДокументОснование"), "РеализацияТоваровУслугСсылка")
    element(source, "Ссылка", uid)
    element(source, "Дата", document_datetime(data))
    element(source, "Номер", data["number"])
    org(source, data)
    element(row, "УчитыватьИсправлениеИсходногоДокумента", "false")
    status(invoice, data)


def cash_register(parent, data):
    node = reference(parent, "КассаККМ", data, "cash_register")
    org(node, data)
    warehouse(node, data)


def document_datetime(data):
    return f"{data['date']}T{data.get('time') or '00:00:00'}"


def production_material_rows(document):
    if document.data.get("material_allocation"):
        return []
    return document.data.get("materials", [])


def production_materials(record, data, materials, outputs, uid):
    if not materials:
        return
    by_id = {row["item_id"]: row for row in outputs}
    table = element(record, "Материалы")
    for i, row in enumerate(materials, 1):
        line = element(table, "Строка")
        element(line, "НомерСтрокиДокумента", i)
        reference(element(line, "ДанныеНоменклатуры"), "Номенклатура", row, "item")
        classifier(line, "ЕдиницаИзмерения", row["unit_id"], row["unit_code"], row["unit_name"])
        element(line, "Количество", row["quantity"])
        element(line, "СчетУчета", row["account"])
        expenses(line, data, row)
        warehouse(line, data)
        element(line, "ТипЗапасов", row["stock_type"])
        element(line, "ИдентификаторСтроки", uuid5(uid, f"materials:{i}"))
        reference(line, "Продукция", by_id[row["output_item_id"]], "item")


def retail_xml(record, data, rows, kind, uid):
    data = {**data, "includes_vat": "true"}
    cash, card = Decimal(data["cash_paid"]), Decimal(data["card_paid"])
    total = money(sum((line_amount(row) for row in rows), Decimal(0)))
    verify_retail_payment(data, total)
    if kind == "retail-receipt":
        keys = element(record, "КлючевыеСвойства")
        element(keys, "Ссылка", uid)
        element(keys, "Дата", document_datetime(data))
        element(keys, "НомерКассовойСмены", data["shift"])
        cash_register(keys, data)
        element(keys, "НомерВПрограмме", data["number"])
        element(keys, "НомерЧекаККМ", data["receipt_number"])
        element(keys, "ЕстьДвижениеНаличных", str(bool(cash)).lower())
        element(keys, "ЕстьДвижениеБезналичных", str(bool(card)).lower())
        element(keys, "ЕстьДвижениеТоваров", "true")
        element(keys, "ЭтоВозврат", "false")
        element(keys, "ВключенВОРП", data["in_shift_report"])
        operation = element(record, "ДанныеОперацииККМ")
        currency(operation, "Валюта", data)
        element(operation, "Сумма", total)
    else:
        keys = element(record, "КлючевыеСвойства")
        element(keys, "Ссылка", uid)
        element(keys, "Дата", document_datetime(data))
        element(keys, "Номер", data["number"])
        org(keys, data)
        currency(record, "Валюта", data)
        element(record, "Сумма", total)
        element(record, "СуммаВключаетНДС", "true")
        reference(record, "Подразделение", data, "department")
        warehouse(record, data)
        element(record, "Налогообложение", data["tax_mode"])
        currency(reference(record, "ТипЦен", data, "price_type"), "ВалютаЦены", data)
        cash_register(record, data)
    goods = element(record, "ТоварыПродажа")
    for i, row in enumerate(rows, 1):
        goods_fields(element(goods, "Строка"), data, row, kind, i, uid)
    if card:
        payment = element(element(record, "ОплатаПлатежнымиКартами"), "Строка")
        element(payment, "СуммаОплаты", card)
        reference(payment, "Эквайрер", data, "acquirer", kind="ЮридическоеЛицо")
        agreement(payment, data | {
            "partner_id": data["acquirer_id"], "partner_name": data["acquirer_name"],
            "partner_type": "ЮридическоеЛицо", "contract_id": data["acquirer_contract_id"],
            "contract_name": data["acquirer_contract_name"],
        }, False, "ДоговорЭквайрера")
    if kind == "retail-receipt":
        payments = element(record, "ОплатыККМ")
        for label, amount in (("Наличные", cash), ("Электронно", card)):
            if amount:
                payment = element(payments, "Строка")
                element(payment, "Сумма", amount)
                element(payment, "ТипОплаты", label)
        element(record, "ПризнакСпособаРасчета", "ПередачаСПолнойОплатой")
        element(record, "Налогообложение", data["tax_mode"])
    status(record, data)


def build_xml(document, created_at):
    kind, data, uid = document.kind, document.data["header"], getattr(document, "exchange_uid", document.uid)
    rows = document.data["lines"]
    root = ET.Element("Message")
    header = element(root, "Header", ns=MESSAGE)
    element(header, "Format", ED, MESSAGE)
    element(header, "CreationDate", timezone.localtime(created_at).isoformat(timespec="seconds")[:19], MESSAGE)
    element(header, "AvailableVersion", "1.20", MESSAGE)
    body = element(root, "Body")
    record = element(body, "Документ." + OPERATIONS[kind].xml_type)
    if kind in RETAIL:
        retail_xml(record, data, rows, kind, uid)
        ET.indent(root, space="  ")
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    keys = element(record, "КлючевыеСвойства")
    element(keys, "Ссылка", uid)
    element(keys, "Дата", document_datetime(data))
    element(keys, "Номер", data["number"])
    if kind != "prices":
        org(keys, data)
    if kind == "supplier":
        incoming = element(keys, "ДанныеВходящегоДокумента")
        element(incoming, "НомерВходящегоДокумента", data["incoming_number"])
        element(incoming, "ДатаВходящегоДокумента", data["incoming_date"])
        partner(keys, data)
    if kind in COMMERCIAL:
        total = commercial_total(rows, data)
    if kind == "surplus":
        total = money(sum((line_amount(row) for row in rows), Decimal(0)))
    if kind == "transfer":
        warehouse(record, data, "СкладОтправитель")
        warehouse(record, data, "СкладПолучатель", "destination")
    if kind == "assembly":
        element(record, "ВидОперации", "Сборка")
        warehouse(record, data)
        item = {"item_id": data["result_id"], "item_name": data["result_name"]}
        reference(element(record, "ДанныеНоменклатуры"), "Номенклатура", item, "item")
        classifier(record, "ЕдиницаИзмерения", data["result_unit_id"], data["result_unit_code"], data["result_unit_name"])
        element(record, "Количество", data["result_quantity"])
        element(record, "ТипЗапасов", data["result_stock_type"])
    if kind == "staff":
        reference(record, "Подразделение", data, "department")
    if kind in {"staff", "counts", "surplus", "consume", "writeoff"}:
        if kind == "counts" and data.get("employee_id"):
            reference(record, "ОтветственноеЛицо", data, "employee")
        warehouse(record, data)
    if kind == "counts":
        optional(record, "ДокументОснованиеВид", data.get("order_kind"))
        optional(record, "ДокументОснованиеДата", data.get("order_date"))
        optional(record, "ДокументОснованиеНомер", data.get("order_number"))
        element(record, "ПричинаПроведенияИнвентаризации", data["reason"])
        element(record, "ДатаНачалаИнвентаризации", data["from_date"])
        element(record, "ДатаОкончанияИнвентаризации", data["to_date"])
    if kind == "surplus":
        element(record, "Сумма", total)
        if data.get("income_id"):
            reference(record, "СтатьяДоходов", data, "income")
    if kind in {"surplus", "writeoff"}:
        optional(record, "Основание", data.get("basis"))
    inventory = getattr(document, "source", {}).get("inventory")
    if inventory:
        if kind == "surplus":
            link = element(record, "Инвентаризация")
            element(link, "Ссылка", inventory["uid"])
            element(link, "Дата", document_datetime(inventory))
            element(link, "Номер", inventory["number"])
            org(link, data)
        elif kind == "writeoff":
            element(record, "Сумма", money(sum((line_amount(row) for row in rows), Decimal(0))))
    if kind == "prices":
        price_type = reference(record, "ТипЦен", data, "price_type")
        currency(price_type, "ВалютаЦены", data)
    if kind in {"sale", "service", "customer"}:
        if kind == "customer":
            element(record, "СпособДоставки", data["delivery"])
        else:
            element(record, "ВидОперации", "РеализацияКлиенту")
        currency(record, "Валюта", data)
        element(record, "Сумма", total)
        if kind != "customer":
            element(record, "СуммаВключаетНДС", data["includes_vat"])
        if kind == "sale":
            warehouse(record, data)
        partner(record, data)
        settlement(record, data, True)
        if kind == "customer":
            element(record, "СуммаВключаетНДС", data["includes_vat"])
            bank = element(record, "БанковскийСчетОрганизации")
            element(bank, "Ссылка", data["bank_account_id"])
            element(bank, "НомерСчета", data["bank_account_number"])
            org(element(bank, "Владелец"), data, name="ОрганизацииСсылка")
        else:
            element(record, "Налогообложение", data["tax_mode"])
            element(record, "ВидЭД", "ТОРГ12")

    goods = element(record, {"service": "Услуги", "production": "Продукция"}.get(kind, "Товары"))
    for i, row in enumerate(rows, 1):
        goods_fields(element(goods, "Строка"), data, row, kind, i, uid)

    if kind == "production":
        currency(record, "Валюта", data)
        element(record, "ВидОперации", "ВыпускПродукцииНаСклад")
        reference(record, "Подразделение", data, "department")
        expenses(record, data)
        warehouse(record, data)
        production_materials(record, data, production_material_rows(document), rows, uid)
    if kind == "assembly":
        element(record, "СчетУчета", data["result_account"])
    if kind == "supplier":
        currency(record, "Валюта", data)
        element(record, "ВидОперации", "ПокупкаУПоставщика")
        element(record, "Сумма", total)
        element(record, "СуммаВключаетНДС", data["includes_vat"])
        if data.get("department_id"):
            reference(record, "Подразделение", data, "department")
        warehouse(record, data)
        settlement(record, data, False)
        element(record, "Налогообложение", data["tax_mode"])
    if kind in {"sale", "service", "supplier"}:
        element(record, "СпособПогашенияЗадолженности", "Автоматически")
    status(record, data, remember_number=kind == "prices")
    upd = kind == "sale" and data.get("sale_format") == "upd"
    if kind in {"sale", "service", "supplier"}:
        element(record, "ЭтоУПД", "true" if upd or kind == "supplier" and data.get("incoming_upd") else "false")
    if upd:
        sales_invoice(body, data, uid, total, rows)
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
