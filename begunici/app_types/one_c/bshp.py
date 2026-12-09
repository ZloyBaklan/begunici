from uuid import NAMESPACE_URL, uuid5
from xml.etree import ElementTree as ET

from django.utils import timezone

from .enterprise import ED, book_amount, line_amount, production_material_rows


RULES = {
    "counts": "ИнвентаризацияТоваровНаСкладе",
    "production": "ОтчетПроизводстваЗаСмену",
    "surplus": "ОприходованиеТоваров",
}
RULES_ID = str(uuid5(NAMESPACE_URL, "begunici:one-c:bshp-accounting-fields:v1"))
UID = "{УникальныйИдентификатор}"
ACCOUNT = "ПланСчетовСсылка.Хозрасчетный"
ITEM = "СправочникСсылка.Номенклатура"


def _property(parent, name, kind, value=None):
    node = ET.SubElement(parent, "Свойство", {"Имя": name, "Тип": kind})
    if value is not None:
        ET.SubElement(node, "Значение").text = str(value)
    return node


def _reference(parent, name, kind, value, *, key=UID):
    node = _property(parent, name, kind)
    _property(ET.SubElement(node, "Ссылка"), key, "Строка", value)


def _number(parent, name, value):
    _property(parent, name, "Число", value)


def _account(parent, name, code):
    _reference(parent, name, ACCOUNT, code, key="Код")


def _rule(parent, name):
    node = ET.SubElement(parent, "Правило")
    for key, value in (("Код", name), ("Источник", "ДокументСсылка." + name), ("Приемник", "ДокументСсылка." + name)):
        ET.SubElement(node, key).text = value


def _envelope(created_at):
    stamp = timezone.localtime(created_at).isoformat(timespec="seconds")[:19]
    root = ET.Element("ФайлОбмена", {
        "ВерсияФормата": "2.0", "ДатаВыгрузки": stamp,
        "НачалоПериодаВыгрузки": "0001-01-01T00:00:00", "ОкончаниеПериодаВыгрузки": "0001-01-01T00:00:00",
        "ИмяКонфигурацииИсточника": "Begunici", "ИмяКонфигурацииПриемника": "БухгалтерияПредприятия",
        "ИдПравилКонвертации": RULES_ID, "Комментарий": "Begunici: счета и аналитика БСХП",
    })
    rules = ET.SubElement(root, "ПравилаОбмена")
    for name, value in (
        ("ВерсияФормата", "2.01"), ("Ид", RULES_ID), ("Наименование", "Счета и аналитика Begunici"),
        ("ДатаВремяСоздания", stamp), ("Источник", "Begunici"), ("Приемник", "БухгалтерияПредприятия"),
        ("Параметры", None), ("Обработки", None), ("ПравилаКонвертацииОбъектов", None),
        ("ПравилаОчисткиДанных", None), ("Алгоритмы", None), ("Запросы", None),
    ):
        ET.SubElement(rules, name).text = value
    return root


def _materials(parent, document):
    materials = production_material_rows(document)
    if not materials:
        return
    table = ET.SubElement(parent, "ТабличнаяЧасть", {"Имя": "Материалы"})
    for row in materials:
        line = ET.SubElement(table, "Запись")
        _reference(line, "Номенклатура", ITEM, row["item_id"])
        _number(line, "Количество", row["quantity"])
        _account(line, "Счет", row["account"])
        _reference(line, "СтатьяЗатрат", "СправочникСсылка.СтатьиЗатрат", row["expense_id"])
        _reference(line, "НоменклатурнаяГруппа", "СправочникСсылка.НоменклатурныеГруппы", row["group_id"])
        _reference(line, "Продукция", ITEM, row["output_item_id"])


def _goods(parent, kind, rows):
    table = ET.SubElement(parent, "ТабличнаяЧасть", {"Имя": "Товары"})
    for row in rows:
        line = ET.SubElement(table, "Запись")
        total = line_amount(row)
        _reference(line, "Номенклатура", ITEM, row["item_id"])
        _number(line, "Количество", row["quantity"])
        if kind == "counts":
            _number(line, "КоличествоУчет", row["book_quantity"])
        _number(line, "Цена", row["price"])
        _number(line, "Сумма", total)
        if kind == "counts":
            _number(line, "СуммаУчет", book_amount(row))
        else:
            _number(line, "ЦенаВРознице", row["price"])
            _number(line, "СуммаВРознице", total)
        _account(line, "СчетУчета", row["account"])


def _serialize(root):
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build_fields_xml(document, created_at):
    name = RULES[document.kind]
    root = _envelope(created_at)
    _rule(root.find("ПравилаОбмена/ПравилаКонвертацииОбъектов"), name)
    record = ET.SubElement(root, "Объект", {"Нпп": "1", "Тип": "ДокументСсылка." + name, "ИмяПравила": name})
    _property(ET.SubElement(record, "Ссылка", {"Нпп": "1"}), UID, "Строка", document.exchange_uid)
    if document.kind == "production":
        _account(record, "СчетЗатрат", document.data["header"]["expense_account"])
        _materials(record, document)
    else:
        _goods(record, document.kind, document.data["lines"])
    return _serialize(root)


def bundle_xml(documents, *, fields):
    if not fields:
        root, *others = (ET.fromstring(bytes(doc.xml)) for doc in documents)
        body = root.find(f"{{{ED}}}Body")
        for part in others:
            body.extend(part.find(f"{{{ED}}}Body"))
        return _serialize(root)

    root = _envelope(max(doc.prepared_at for doc in documents))
    rules = root.find("ПравилаОбмена/ПравилаКонвертацииОбъектов")
    names = set()
    for i, doc in enumerate(documents, 1):
        part = ET.fromstring(bytes(doc.bshp_xml))
        record = part.find("Объект")
        name = record.attrib["ИмяПравила"]
        if name not in names:
            rules.append(part.find("ПравилаОбмена/ПравилаКонвертацииОбъектов/Правило"))
            names.add(name)
        record.set("Нпп", str(i))
        record.find("Ссылка").set("Нпп", str(i))
        root.append(record)
    return _serialize(root)
